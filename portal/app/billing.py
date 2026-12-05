"""Prepaid credit accounting on top of gateway usage and hard monthly budgets.

* Balance = sum of the user's ledger (top-ups, admin adjustments, bonuses, usage).
* Usage: the gateway attributes an estimated cost (alias prices) to every attempt of an
  identity. Each sync charges the growth of that all-time total since the last sync.
* Enforcement: each user's identity gets a hard budget for the current and the next UTC
  month equal to "already settled this month + current balance", so the gateway itself
  refuses requests (HTTP 429 insufficient_quota) once the prepaid balance is used up.
"""

from __future__ import annotations

import logging
import secrets
import threading

from .db import Database
from .gateway import Gateway, GatewayError, next_period

log = logging.getLogger("portal.billing")


class Billing:
    def __init__(self, db: Database, gateway: Gateway) -> None:
        self.db = db
        self.gateway = gateway
        self._lock = threading.Lock()
        self.last_error: str | None = None

    # ------------------------------------------------------------ provisioning
    def provision_user(self, user_id: int) -> str:
        """Create the gateway identity for a portal user and grant public models."""
        user = self.db.user(user_id)
        if user is None:
            raise ValueError("unknown user")
        if user["identity_id"]:
            return str(user["identity_id"])
        identity_id = f"u{user_id}-{secrets.token_hex(3)}"
        self.gateway.ensure_initialized()
        self.gateway.create_identity(identity_id, f"{user['name']} <{user['email']}>")
        self.db.set_identity(user_id, identity_id)
        bonus = _usd_to_nano(self.db.settings().get("signup_credit_usd", "0"))
        if bonus > 0:
            self.db.add_credit(
                user_id,
                kind="bonus",
                amount_nano=bonus,
                description="가입 축하 크레딧",
                ref=f"signup:{user_id}",
            )
        self.sync(user_ids={user_id})
        return identity_id

    # -------------------------------------------------------------------- sync
    def sync(self, user_ids: set[int] | None = None) -> None:
        """Settle usage, then push grants and budgets to the gateway."""
        with self._lock:
            try:
                self._sync(user_ids)
                self.last_error = None
            except Exception as exc:  # keep the background loop alive
                self.last_error = str(exc)
                log.exception("billing sync failed")
                if user_ids is not None:
                    raise

    def _sync(self, user_ids: set[int] | None) -> None:
        if not self.gateway.initialized():
            return
        period = self.gateway.current_period()
        upcoming = next_period(period)
        # Read budgets before usage: a request settling in between is then charged to the
        # balance before it shows in `settled`, which can only make the limit stricter.
        budgets = self.gateway.identity_budgets(period)
        upcoming_budgets = self.gateway.identity_budgets(upcoming)
        usage = self.gateway.usage()
        settings = self.db.settings()

        models = self.gateway.models()
        meta = self.db.model_meta()
        auto_publish = settings.get("auto_publish_models") == "1"
        for model in models:
            if model.alias_id not in meta:
                self.db.ensure_model(model.alias_id, public=auto_publish)
        meta = self.db.model_meta()
        # Unpriced models are never granted: with strict unknown-cost budgets one unpriced
        # attempt would freeze the identity's whole monthly allocation.
        active_aliases = {m.alias_id for m in models if m.active and m.priced}
        public = {alias for alias, row in meta.items() if row["public"] and alias in active_aliases}
        grants = self.gateway.grants()

        for user in self.db.users():
            identity = user["identity_id"]
            if not identity or (user_ids is not None and user["id"] not in user_ids):
                continue
            cost = usage[identity].cost_nano if identity in usage else 0
            self.db.settle_usage(int(user["id"]), cost)
            balance = self.db.balance(int(user["id"]))
            available = max(0, balance) if user["status"] == "active" else 0

            for alias in public:
                if (identity, alias) not in grants:
                    try:
                        self.gateway.add_grant(identity, alias)
                    except GatewayError as exc:
                        log.warning("grant %s -> %s failed: %s", identity, alias, exc)
            for granted_identity, alias in grants:
                if granted_identity == identity and alias not in public:
                    self.gateway.remove_grant(identity, alias)

            self._apply_budget(period, identity, budgets.get(identity), available)
            self._apply_budget(upcoming, identity, upcoming_budgets.get(identity), available)

    def _apply_budget(self, period: str, identity: str, current, available: int) -> None:
        if current is None:
            # A new budget backfills this month's already-settled attempts; set it, then
            # correct the limit with the settled amount it reports.
            self.gateway.set_identity_budget(period, identity, available)
            current = self.gateway.identity_budgets(period).get(identity)
            if current is None:
                return
        target = current.settled_nano + available
        if current.limit_nano != target or not current.strict_unknown_cost:
            self.gateway.set_identity_budget(period, identity, target)


def _usd_to_nano(value: str) -> int:
    try:
        return max(0, round(float(value) * 1_000_000_000))
    except ValueError:
        return 0
