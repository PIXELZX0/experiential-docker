"""Environment configuration for the portal."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _flag(name: str, default: bool) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    exp_root: Path
    data_dir: Path
    gateway_url: str
    public_url: str
    api_base_url: str
    secret_key: str
    cookie_secure: bool
    sync_seconds: float
    stripe_secret_key: str
    stripe_webhook_secret: str
    dodo_api_key: str
    dodo_webhook_secret: str
    dodo_product_id: str
    dodo_environment: str
    admin_email: str
    admin_password: str
    exp_bin: str

    @property
    def db_path(self) -> Path:
        return self.data_dir / "portal.db"

    @property
    def stripe_enabled(self) -> bool:
        return bool(self.stripe_secret_key)

    @property
    def dodo_enabled(self) -> bool:
        return bool(self.dodo_api_key and self.dodo_product_id)


def _secret_key(data_dir: Path) -> str:
    configured = _env("PORTAL_SECRET_KEY")
    if configured:
        return configured
    path = data_dir / "secret_key"
    if path.exists():
        return path.read_text().strip()
    value = secrets.token_urlsafe(48)
    path.touch(mode=0o600)
    path.write_text(value)
    return value


def _dodo_environment(value: str) -> str:
    value = value.strip().lower().replace("-", "_")
    if value in {"test", "test_mode"}:
        return "test_mode"
    if value in {"live", "live_mode"}:
        return "live_mode"
    raise ValueError("DODO_PAYMENTS_ENVIRONMENT must be test_mode or live_mode")


def load_config() -> Config:
    data_dir = Path(_env("PORTAL_DATA_DIR", "/data/portal"))
    data_dir.mkdir(parents=True, exist_ok=True)
    return Config(
        exp_root=Path(_env("EXP_ROOT", "/data/.exp")),
        data_dir=data_dir,
        gateway_url=_env("GATEWAY_URL", "http://127.0.0.1:8000").rstrip("/"),
        public_url=_env("PORTAL_PUBLIC_URL").rstrip("/"),
        api_base_url=_env("PORTAL_API_BASE_URL").rstrip("/"),
        secret_key=_secret_key(data_dir),
        cookie_secure=_flag("PORTAL_COOKIE_SECURE", False),
        sync_seconds=max(3.0, float(_env("PORTAL_SYNC_SECONDS", "15"))),
        stripe_secret_key=_env("STRIPE_SECRET_KEY"),
        stripe_webhook_secret=_env("STRIPE_WEBHOOK_SECRET"),
        dodo_api_key=_env("DODO_PAYMENTS_API_KEY"),
        dodo_webhook_secret=_env("DODO_PAYMENTS_WEBHOOK_KEY"),
        dodo_product_id=_env("DODO_PAYMENTS_PRODUCT_ID"),
        dodo_environment=_dodo_environment(_env("DODO_PAYMENTS_ENVIRONMENT", "live_mode")),
        admin_email=_env("PORTAL_ADMIN_EMAIL").lower(),
        admin_password=_env("PORTAL_ADMIN_PASSWORD"),
        exp_bin=_env("EXP_BIN", "exp"),
    )
