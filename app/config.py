"""Environment-variable bootstrap config.

Per the design: env vars only bootstrap what the app cannot know before it
starts — OIDC wiring, DB path, port, cookie secret, and mock mode. Everything
else (SIM tokens, thresholds, ntfy settings, polling) lives in SQLite and is
edited through the web UI.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # Storage
    db_path: str = field(default_factory=lambda: os.environ.get("DB_PATH", "./data/silentlink.db"))

    # HTTP server
    host: str = field(default_factory=lambda: os.environ.get("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.environ.get("PORT", "8080")))

    # Session cookie signing key. Generated if unset (fine for --mock / local;
    # MUST be set in k8s so sessions survive restarts).
    cookie_secret: str = field(
        default_factory=lambda: os.environ.get("COOKIE_SECRET") or secrets.token_urlsafe(48)
    )

    # OIDC (Authlib). Required unless auth is disabled (mock / AUTH_DISABLED).
    oidc_issuer: str = field(default_factory=lambda: os.environ.get("OIDC_ISSUER", ""))
    oidc_client_id: str = field(default_factory=lambda: os.environ.get("OIDC_CLIENT_ID", ""))
    oidc_client_secret: str = field(default_factory=lambda: os.environ.get("OIDC_CLIENT_SECRET", ""))
    oidc_scopes: str = field(default_factory=lambda: os.environ.get("OIDC_SCOPES", "openid email profile"))

    # When true, skip OIDC entirely (local prototype / --mock). The whole app is
    # treated as a single trusted user. Never enable in a shared deployment.
    auth_disabled: bool = field(default_factory=lambda: _bool("AUTH_DISABLED", False))

    # When true, the silent.link client returns synthetic data instead of hitting
    # the network. Set by the --mock CLI flag or MOCK env var.
    mock: bool = field(default_factory=lambda: _bool("MOCK", False))

    @property
    def oidc_configured(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret)

    @property
    def auth_enabled(self) -> bool:
        return not (self.auth_disabled or self.mock)


def load_settings() -> Settings:
    return Settings()
