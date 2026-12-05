"""Thin adapter over the Experiential gateway's local management state.

The portal shares the gateway's /data volume, so identities, keys, grants and budgets
are changed through the same Python API the `exp config gateway` CLI uses; the running
gateway reads them from its SQLite store on each request. Catalog-changing operations
(providers, aliases) go through the CLI itself, because they also rewrite models.toml and
catalog snapshots.
"""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from exp.common.config.settings import load_settings
from exp.runtime.gateway.budgets import (
    BudgetScope,
    BudgetScopeKind,
    SQLiteBudgetStore,
    current_budget_period,
)
from exp.runtime.gateway.ledger import SQLiteAttemptLedger
from exp.runtime.gateway.management import GatewayManagement
from exp.runtime.gateway.usage import read_usage_report


class GatewayError(RuntimeError):
    """A gateway operation was rejected."""


@dataclass
class ModelInfo:
    alias_id: str
    alias_name: str
    active: bool
    exact_model_id: str | None = None
    connection: str | None = None
    input_price: int | None = None  # nano-USD per 1M tokens
    cached_input_price: int | None = None
    output_price: int | None = None
    max_output_tokens: int | None = None
    capabilities: dict[str, bool] = field(default_factory=dict)

    @property
    def priced(self) -> bool:
        return self.input_price is not None and self.output_price is not None


@dataclass
class IdentityUsage:
    requests: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cost_nano: int = 0
    unknown_cost_attempts: int = 0
    average_latency_ms: float | None = None


@dataclass
class BudgetInfo:
    limit_nano: int
    settled_nano: int
    reserved_nano: int
    remaining_nano: int
    strict_unknown_cost: bool


def period_of(moment: datetime) -> str:
    return current_budget_period(moment)


def next_period(period: str) -> str:
    year, month = (int(part) for part in period.split("-"))
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{year:04d}-{month:02d}"


class Gateway:
    def __init__(self, root: Path, exp_bin: str = "exp") -> None:
        self.root = root
        self.exp_bin = exp_bin
        self._snapshot_cache: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    # --------------------------------------------------------------- plumbing
    @property
    def management(self) -> GatewayManagement:
        return GatewayManagement(self.root)

    def initialized(self) -> bool:
        return self.management.initialized

    def ensure_initialized(self, display_name: str = "Local") -> None:
        if not self.initialized():
            self.root.mkdir(parents=True, exist_ok=True)
            self.management.initialize(display_name=display_name)

    def status(self) -> dict[str, Any]:
        return self.management.status().model_dump(mode="json")

    def _budget_store(self) -> SQLiteBudgetStore:
        manager = self.management
        manager.require_initialized()
        resources = load_settings(self.root).gateway
        return SQLiteBudgetStore(
            manager.database_path, snapshot_max_bytes=resources.budget_snapshot_max_bytes
        )

    def cli(self, *args: str, timeout: float = 120) -> dict[str, Any]:
        """Run `exp config gateway ...` and return its JSON receipt."""
        command = [self.exp_bin, "config", "gateway", *args, "--root", str(self.root)]
        command += ["--non-interactive", "--json"]
        try:
            proc = subprocess.run(
                command, capture_output=True, text=True, timeout=timeout, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GatewayError(str(exc)) from exc
        if proc.returncode != 0:
            message = _cli_error(proc.stderr or proc.stdout)
            raise GatewayError(message)
        lines = [line for line in proc.stdout.splitlines() if line.strip().startswith("{")]
        return json.loads(lines[-1]) if lines else {}

    # ------------------------------------------------------------- identities
    def create_identity(self, identity_id: str, display_name: str) -> None:
        try:
            self.management.create_identity(identity_id=identity_id, display_name=display_name)
        except ValueError as exc:
            raise GatewayError(str(exc)) from exc

    def update_identity(self, identity_id: str, display_name: str) -> None:
        self.management.update_identity(identity_id=identity_id, display_name=display_name)

    # -------------------------------------------------------------------- keys
    def issue_key(self, identity_id: str, key_id: str) -> tuple[str, str]:
        """Issue a key; returns (raw_key, prefix). The raw key is never stored by the gateway."""
        try:
            issued = self.management.issue_key(identity_id=identity_id, key_id=key_id)
        except ValueError as exc:
            raise GatewayError(str(exc)) from exc
        return issued.raw_key, issued.prefix

    def revoke_key(self, key_id: str) -> None:
        self.management.revoke_key(key_id=key_id)

    def keys(self, identity_id: str) -> dict[str, Any]:
        return {view.key_id: view for view in self.management.keys(identity_id=identity_id)}

    # ------------------------------------------------------------------ grants
    def grants(self) -> set[tuple[str, str]]:
        return {(g.identity_id, g.alias_id) for g in self.management.grants()}

    def add_grant(self, identity_id: str, alias_id: str) -> None:
        try:
            self.management.add_grant(identity_id=identity_id, alias_id=alias_id)
        except Exception as exc:  # sqlite IntegrityError for unknown alias/identity
            raise GatewayError(str(exc)) from exc

    def remove_grant(self, identity_id: str, alias_id: str) -> None:
        self.management.remove_grant(identity_id=identity_id, alias_id=alias_id)

    # ------------------------------------------------------------------ models
    def models(self) -> list[ModelInfo]:
        manager = self.management
        if not manager.initialized:
            return []
        result: list[ModelInfo] = []
        for alias in manager.aliases():
            info = ModelInfo(alias_id=alias.alias_id, alias_name=alias.alias_name, active=alias.active)
            snapshot = self._snapshot(getattr(alias, "snapshot_ref", None))
            deployment = _alias_deployment(snapshot, getattr(alias, "pool_id", None))
            if deployment:
                gateway = deployment.get("gateway") or {}
                prices = gateway.get("prices") or {}
                caps = gateway.get("capabilities") or {}
                info.exact_model_id = deployment.get("exact_model_id")
                info.connection = deployment.get("connection")
                info.input_price = prices.get("input_nano_usd_per_million_tokens")
                info.cached_input_price = prices.get("cached_input_nano_usd_per_million_tokens")
                info.output_price = prices.get("output_nano_usd_per_million_tokens")
                base_caps = deployment.get("capabilities") or {}
                info.max_output_tokens = _first_int(
                    base_caps.get("maximum_output_tokens"), caps.get("maximum_output_tokens")
                )
                info.capabilities = {
                    "tools": bool(base_caps.get("supports_tools")),
                    "streaming": bool(caps.get("supports_streaming", True)),
                    "vision": bool(caps.get("supports_image_input")),
                    "structured": bool(base_caps.get("supports_structured_output")),
                }
            result.append(info)
        return result

    def _snapshot(self, ref: str | None) -> dict[str, Any] | None:
        if not ref:
            return None
        if ref in self._snapshot_cache:
            return self._snapshot_cache[ref]
        path = self.root / "gateway" / ref
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        self._snapshot_cache[ref] = data
        return data

    def providers(self) -> list[dict[str, Any]]:
        manager = self.management
        if not manager.initialized:
            return []
        items = []
        for authority in manager.provider_connections():
            config = authority.config
            items.append(
                {
                    "name": authority.connection_id,
                    "provider": config.provider,
                    "credential_env": config.api_key_env,
                    "base_url": config.base_url,
                }
            )
        return items

    def add_provider(
        self, name: str, provider: str, credential_env: str, base_url: str | None
    ) -> None:
        args = ["provider", "add", name, "--provider", provider, "--credential-env", credential_env]
        if base_url:
            args += ["--base-url", base_url]
        self.cli(*args)

    def upsert_model(
        self,
        *,
        alias: str,
        deployment: str,
        exact_model: str,
        input_price: int,
        output_price: int,
        cached_input_price: int | None,
        max_output_tokens: int,
        supports_tools: bool,
        supports_vision: bool,
        update: bool,
    ) -> None:
        args = [
            "alias",
            "update" if update else "create",
            alias,
            "--deployment",
            deployment,
            "--exact-model",
            exact_model,
            "--input-price",
            str(input_price),
            "--output-price",
            str(output_price),
            "--maximum-output-tokens",
            str(max_output_tokens),
        ]
        if cached_input_price is not None:
            args += ["--cached-input-price", str(cached_input_price)]
        if supports_tools:
            args += ["--supports-tools", "--supports-streaming-tool-arguments"]
        if supports_vision:
            args += ["--supports-image-input"]
        self.cli(*args)

    def disable_model(self, alias: str) -> None:
        self.cli("alias", "disable", alias)

    # ------------------------------------------------------------ usage/budget
    def usage(self) -> dict[str, IdentityUsage]:
        manager = self.management
        if not manager.initialized:
            return {}
        report = read_usage_report(
            SQLiteAttemptLedger(manager.database_path), organization_id=manager.organization_id
        )
        return {
            item.identity_id: IdentityUsage(
                requests=item.requests,
                input_tokens=item.input_tokens,
                cached_input_tokens=item.cached_input_tokens,
                output_tokens=item.output_tokens,
                reasoning_tokens=item.reasoning_tokens,
                cost_nano=item.known_estimated_cost_nano_usd,
                unknown_cost_attempts=item.unknown_cost_attempts,
                average_latency_ms=item.average_latency_ms,
            )
            for item in report.identities
        }

    def identity_budgets(self, period: str) -> dict[str, BudgetInfo]:
        manager = self.management
        if not manager.initialized:
            return {}
        result: dict[str, BudgetInfo] = {}
        for item in self._budget_store().remaining(
            organization_id=manager.organization_id, period=period
        ):
            scope = item.budget.scope
            if scope.kind is not BudgetScopeKind.IDENTITY or scope.identity_id is None:
                continue
            result[scope.identity_id] = BudgetInfo(
                limit_nano=item.budget.limit_nano_usd,
                settled_nano=item.settled_nano_usd,
                reserved_nano=item.reserved_nano_usd,
                remaining_nano=item.remaining_nano_usd,
                strict_unknown_cost=item.budget.strict_unknown_cost,
            )
        return result

    def set_identity_budget(
        self, period: str, identity_id: str, limit_nano: int, *, strict_unknown_cost: bool = True
    ) -> None:
        with self._lock:
            self._budget_store().set_limit(
                organization_id=self.management.organization_id,
                period=period,
                scope=BudgetScope(kind=BudgetScopeKind.IDENTITY, identity_id=identity_id),
                limit_nano_usd=max(0, limit_nano),
                replace=True,
                strict_unknown_cost=strict_unknown_cost,
            )

    @staticmethod
    def current_period() -> str:
        return period_of(datetime.now(UTC))


def _alias_deployment(snapshot: dict[str, Any] | None, pool_id: str | None) -> dict[str, Any] | None:
    if not snapshot:
        return None
    deployments = {d.get("deployment_id"): d for d in snapshot.get("deployments") or []}
    for pool in snapshot.get("pools") or []:
        if pool.get("pool_id") == pool_id:
            for deployment_id in pool.get("deployment_ids") or []:
                if deployment_id in deployments:
                    return deployments[deployment_id]
    return deployments.get(pool_id)


def _first_int(*values: Any) -> int | None:
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _cli_error(text: str) -> str:
    """Pull the human message out of typer's boxed error output."""
    lines = []
    for raw in text.splitlines():
        line = raw.strip().strip("│╭╮╰╯─").strip()
        if not line or line.startswith(("Usage:", "Try '", "Error")):
            continue
        lines.append(line)
    message = " ".join(lines).replace("Invalid value: ", "")
    return message[:500] or "gateway command failed"
