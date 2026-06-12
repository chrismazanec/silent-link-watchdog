"""Environment-variable bootstrap config.

Per the design: env vars only bootstrap what the app cannot know before it
starts — auth wiring, DB path, port, cookie secret, mock mode, and how to
reach silent.link (base URL / proxy). Everything else (SIM tokens, thresholds,
ntfy/webhook settings, polling) lives in SQLite and is edited through the web UI.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field

AUTH_MODES = {"oidc", "password", "none"}

SILENTLINK_DEFAULT_BASE_URL = "https://silent.link"


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _auth_mode_from_env() -> str:
    raw = (os.environ.get("AUTH_MODE") or "").strip().lower()
    if raw:
        if raw not in AUTH_MODES:
            raise ValueError(f"AUTH_MODE must be one of {sorted(AUTH_MODES)}, got {raw!r}")
        return raw
    # Legacy flags (pre-AUTH_MODE) apply only when AUTH_MODE is unset.
    if _bool("AUTH_DISABLED") or _bool("MOCK"):
        return "none"
    return "oidc"


@dataclass(frozen=True)
class Settings:
    # Storage
    db_path: str = field(default_factory=lambda: os.environ.get("DB_PATH", "./data/silentlink.db"))

    # HTTP server
    host: str = field(default_factory=lambda: os.environ.get("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.environ.get("PORT", "8080")))

    # Session cookie signing key. Generated if unset (fine for --mock / local;
    # MUST be set in real deployments so sessions survive restarts).
    cookie_secret: str = field(
        default_factory=lambda: os.environ.get("COOKIE_SECRET") or secrets.token_urlsafe(48)
    )

    # Auth mode: "oidc" (default), "password" (single shared password), or
    # "none" (trusted box / private network only).
    auth_mode: str = field(default_factory=_auth_mode_from_env)

    # Password mode: either the plain password or (preferred for k8s Secrets)
    # its hash from `python -m app --hash-password`. Hash wins when both set.
    auth_password: str = field(default_factory=lambda: os.environ.get("AUTH_PASSWORD", ""))
    auth_password_hash: str = field(default_factory=lambda: os.environ.get("AUTH_PASSWORD_HASH", ""))

    # OIDC (Authlib). Required when auth_mode == "oidc".
    oidc_issuer: str = field(default_factory=lambda: os.environ.get("OIDC_ISSUER", ""))
    oidc_client_id: str = field(default_factory=lambda: os.environ.get("OIDC_CLIENT_ID", ""))
    oidc_client_secret: str = field(default_factory=lambda: os.environ.get("OIDC_CLIENT_SECRET", ""))
    oidc_scopes: str = field(default_factory=lambda: os.environ.get("OIDC_SCOPES", "openid email profile"))

    # Legacy escape hatch (pre-AUTH_MODE): kept so old deployments keep working.
    # Equivalent to AUTH_MODE=none when AUTH_MODE itself is unset.
    auth_disabled: bool = field(default_factory=lambda: _bool("AUTH_DISABLED", False))

    # When true, the silent.link client returns synthetic data instead of hitting
    # the network. Set by the --mock CLI flag or MOCK env var.
    mock: bool = field(default_factory=lambda: _bool("MOCK", False))

    # silent.link endpoint. Point base_url at the publicly advertised .onion
    # mirror and proxy at a Tor SOCKS port (e.g. socks5://tor:9050) to poll
    # over Tor. Empty proxy = direct connection.
    silentlink_base_url: str = field(
        default_factory=lambda: os.environ.get("SILENTLINK_BASE_URL") or SILENTLINK_DEFAULT_BASE_URL
    )
    silentlink_proxy: str = field(default_factory=lambda: os.environ.get("SILENTLINK_PROXY", ""))

    @property
    def oidc_configured(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret)

    @property
    def auth_enabled(self) -> bool:
        return self.auth_mode != "none"

    @property
    def password_configured(self) -> bool:
        return bool(self.auth_password or self.auth_password_hash)


def load_settings() -> Settings:
    return Settings()
