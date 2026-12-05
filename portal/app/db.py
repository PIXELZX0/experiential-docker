"""Portal SQLite store: users, credit ledger, API key names, payments, settings.

Money is stored as integer nano-USD (1 USD = 1_000_000_000), the same unit the
gateway uses for prices, budgets and attributed cost.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

NANO = 1_000_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    status TEXT NOT NULL DEFAULT 'active',
    identity_id TEXT UNIQUE,
    billed_cost_nano INTEGER NOT NULL DEFAULT 0,
    playground_key TEXT,
    playground_key_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL,
    amount_nano INTEGER NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    ref TEXT UNIQUE,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_user_day ON ledger(user_id, day);
CREATE TABLE IF NOT EXISTS api_keys (
    key_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    prefix TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    provider TEXT NOT NULL,
    session_id TEXT NOT NULL UNIQUE,
    amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL,
    credits_nano INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS models (
    alias_id TEXT PRIMARY KEY,
    public INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, str] = {
    "site_name": "Gateway Cloud",
    "allow_signup": "1",
    "signup_credit_usd": "0",
    "min_topup_usd": "5",
    "max_topup_usd": "500",
    "auto_publish_models": "1",
    "announcement": "",
    "api_base_url": "",
}


def now_text() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---------------------------------------------------------------- settings
    def settings(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        merged = dict(DEFAULT_SETTINGS)
        merged.update({row["key"]: row["value"] for row in rows})
        return merged

    def set_settings(self, values: dict[str, str]) -> None:
        with self.connect() as conn:
            conn.executemany(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(values.items()),
            )

    # ------------------------------------------------------------------- users
    def user_count(self) -> int:
        with self.connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def create_user(self, *, email: str, name: str, password_hash: str, role: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO users(email, name, password_hash, role, created_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (email, name, password_hash, role, now_text()),
            )
            return int(cur.lastrowid or 0)

    def set_identity(self, user_id: int, identity_id: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE users SET identity_id = ? WHERE id = ?", (identity_id, user_id))

    def user(self, user_id: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def user_by_email(self, email: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

    def users(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT u.*, COALESCE(SUM(l.amount_nano), 0) AS balance_nano,
                       COALESCE(-SUM(CASE WHEN l.kind = 'usage' THEN l.amount_nano END), 0)
                           AS spent_nano
                FROM users u LEFT JOIN ledger l ON l.user_id = u.id
                GROUP BY u.id ORDER BY u.id
                """
            ).fetchall()

    def update_user(self, user_id: int, **fields: Any) -> None:
        allowed = {"name", "password_hash", "role", "status", "playground_key", "playground_key_id"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        with self.connect() as conn:
            conn.execute(
                f"UPDATE users SET {', '.join(f'{k} = ?' for k in keys)} WHERE id = ?",
                (*[fields[k] for k in keys], user_id),
            )

    # ------------------------------------------------------------------ ledger
    def balance(self, user_id: int) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount_nano), 0) FROM ledger WHERE user_id = ?", (user_id,)
            ).fetchone()
        return int(row[0])

    def add_credit(
        self,
        user_id: int,
        *,
        kind: str,
        amount_nano: int,
        description: str,
        ref: str | None = None,
    ) -> bool:
        """Insert one ledger entry. A repeated ``ref`` is ignored (idempotent)."""
        stamp = now_text()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO ledger(user_id, kind, amount_nano, description, ref, day, "
                "created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, kind, amount_nano, description, ref, today(), stamp, stamp),
            )
            return cur.rowcount == 1

    def settle_usage(self, user_id: int, total_cost_nano: int) -> int:
        """Charge the cost the gateway attributed since the last settlement.

        Usage is folded into one ledger row per user per UTC day. Returns the delta charged.
        """
        day = today()
        stamp = now_text()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT billed_cost_nano FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            delta = total_cost_nano - int(row["billed_cost_nano"])
            if delta <= 0:
                return 0
            conn.execute(
                "UPDATE users SET billed_cost_nano = ? WHERE id = ?", (total_cost_nano, user_id)
            )
            conn.execute(
                """
                INSERT INTO ledger(user_id, kind, amount_nano, description, ref, day,
                                   created_at, updated_at)
                VALUES(?, 'usage', ?, 'API 사용료', ?, ?, ?, ?)
                ON CONFLICT(ref) DO UPDATE SET amount_nano = amount_nano + excluded.amount_nano,
                    updated_at = excluded.updated_at
                """,
                (user_id, -delta, f"usage:{user_id}:{day}", day, stamp, stamp),
            )
            return delta

    def ledger(self, user_id: int, limit: int = 50) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM ledger WHERE user_id = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()

    def daily_usage(self, user_id: int | None, since_day: str) -> dict[str, int]:
        query = "SELECT day, -SUM(amount_nano) AS cost FROM ledger WHERE kind = 'usage' AND day >= ?"
        params: list[Any] = [since_day]
        if user_id is not None:
            query += " AND user_id = ?"
            params.append(user_id)
        query += " GROUP BY day"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return {row["day"]: int(row["cost"]) for row in rows}

    def spent_since(self, user_id: int, since_day: str) -> int:
        return sum(self.daily_usage(user_id, since_day).values())

    def totals(self) -> dict[str, int]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT
                  COALESCE(SUM(CASE WHEN kind = 'topup' THEN amount_nano END), 0) AS topups,
                  COALESCE(-SUM(CASE WHEN kind = 'usage' THEN amount_nano END), 0) AS usage,
                  COALESCE(SUM(amount_nano), 0) AS outstanding
                FROM ledger
                """
            ).fetchone()
        return {k: int(row[k]) for k in row.keys()}

    # ---------------------------------------------------------------- api keys
    def add_api_key(self, *, key_id: str, user_id: int, name: str, prefix: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO api_keys(key_id, user_id, name, prefix, created_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (key_id, user_id, name, prefix, now_text()),
            )

    def api_keys(self, user_id: int) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM api_keys WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
            ).fetchall()

    def api_key(self, key_id: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute("SELECT * FROM api_keys WHERE key_id = ?", (key_id,)).fetchone()

    def revoke_api_key(self, key_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE key_id = ? AND revoked_at IS NULL",
                (now_text(), key_id),
            )

    # ---------------------------------------------------------------- payments
    def create_payment(
        self,
        *,
        user_id: int,
        provider: str,
        session_id: str,
        amount_minor: int,
        currency: str,
        credits_nano: int,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO payments(user_id, provider, session_id, amount_minor, currency, "
                "credits_nano, status, created_at) VALUES(?, ?, ?, ?, ?, ?, 'pending', ?)",
                (user_id, provider, session_id, amount_minor, currency, credits_nano, now_text()),
            )

    def payment(self, session_id: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM payments WHERE session_id = ?", (session_id,)
            ).fetchone()

    def complete_payment(
        self, session_id: str, credits_nano: int | None = None
    ) -> sqlite3.Row | None:
        """Mark a payment paid and credit it exactly once. Returns it if newly paid.

        A payment that an earlier event marked failed or expired can still complete (a
        customer may retry inside the same checkout). `credits_nano` overrides the amount
        recorded at checkout, e.g. when the provider reports a smaller paid amount.
        """
        stamp = now_text()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM payments WHERE session_id = ? AND status != 'paid'",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            credits = row["credits_nano"] if credits_nano is None else max(0, credits_nano)
            conn.execute(
                "UPDATE payments SET status = 'paid', completed_at = ?, credits_nano = ? "
                "WHERE session_id = ?",
                (stamp, credits, session_id),
            )
            amount = row["amount_minor"] / 100
            conn.execute(
                "INSERT OR IGNORE INTO ledger(user_id, kind, amount_nano, description, ref, day, "
                "created_at, updated_at) VALUES(?, 'topup', ?, ?, ?, ?, ?, ?)",
                (
                    row["user_id"],
                    credits,
                    f"크레딧 충전 ({amount:,.2f} {row['currency'].upper()})",
                    f"payment:{session_id}",
                    today(),
                    stamp,
                    stamp,
                ),
            )
            return row

    def mark_payment(self, session_id: str, status: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE payments SET status = ? WHERE session_id = ? AND status = 'pending'",
                (status, session_id),
            )

    def payments(self, user_id: int | None = None, limit: int = 100) -> list[sqlite3.Row]:
        query = "SELECT p.*, u.email FROM payments p JOIN users u ON u.id = p.user_id"
        params: list[Any] = []
        if user_id is not None:
            query += " WHERE p.user_id = ?"
            params.append(user_id)
        query += " ORDER BY p.id DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            return conn.execute(query, params).fetchall()

    # ------------------------------------------------------------------ models
    def model_meta(self) -> dict[str, sqlite3.Row]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM models").fetchall()
        return {row["alias_id"]: row for row in rows}

    def ensure_model(self, alias_id: str, public: bool) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO models(alias_id, public) VALUES(?, ?)",
                (alias_id, int(public)),
            )

    def set_model(self, alias_id: str, *, public: bool, description: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO models(alias_id, public, description) VALUES(?, ?, ?) "
                "ON CONFLICT(alias_id) DO UPDATE SET public = excluded.public, "
                "description = excluded.description",
                (alias_id, int(public), description),
            )
