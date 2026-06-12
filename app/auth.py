"""Authentication: OIDC (Authlib), shared password, or none — per AUTH_MODE.

The session layer is mode-agnostic: every mode that authenticates ends with a
user dict in ``request.session["user"]``, and ``require_user`` guards routes
the same way regardless of how the session was issued. "none" mode lets
everyone through as a single synthetic local user — for a trusted box or a
private network only. ``/metrics`` + ``/healthz`` are always unauthenticated.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets

from authlib.integrations.starlette_client import OAuth
from fastapi import Request
from starlette.exceptions import HTTPException

from .config import Settings

log = logging.getLogger("silentlink.auth")

LOCAL_USER = {"sub": "local", "email": "local@localhost", "name": "Local User"}

# OWASP-recommended order of magnitude for PBKDF2-HMAC-SHA256 (2024+).
PBKDF2_ITERATIONS = 600_000


def create_oauth(settings: Settings) -> OAuth | None:
    if settings.auth_mode != "oidc":
        return None
    if not settings.oidc_configured:
        # Don't crash at import/startup — the app still serves /healthz and
        # /metrics. Login will return a clear error until OIDC is configured.
        log.warning(
            "AUTH_MODE=oidc but OIDC is not configured (set OIDC_ISSUER/"
            "OIDC_CLIENT_ID/OIDC_CLIENT_SECRET, or switch AUTH_MODE); "
            "login will be unavailable."
        )
        return None
    oauth = OAuth()
    oauth.register(
        name="oidc",
        server_metadata_url=settings.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration",
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret,
        client_kwargs={"scope": settings.oidc_scopes},
    )
    return oauth


# --- password mode (stdlib only — no new dependency) -------------------------

def hash_password(plain: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Hash for the AUTH_PASSWORD_HASH env var (see `python -m app --hash-password`)."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", plain.encode(), salt.encode(), iterations)
    return f"pbkdf2-sha256${iterations}${salt}${digest.hex()}"


def _verify_hash(plain: str, encoded: str) -> bool:
    try:
        scheme, iters, salt, hexdigest = encoded.split("$")
        if scheme != "pbkdf2-sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", plain.encode(), salt.encode(), int(iters))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), hexdigest)


def verify_password(plain: str, settings: Settings) -> bool:
    """Check a login attempt against AUTH_PASSWORD_HASH or plain AUTH_PASSWORD."""
    if settings.auth_password_hash:
        return _verify_hash(plain, settings.auth_password_hash)
    if settings.auth_password:
        return hmac.compare_digest(plain.encode(), settings.auth_password.encode())
    return False


# --- guards -------------------------------------------------------------------

def current_user(request: Request) -> dict | None:
    settings: Settings = request.app.state.settings
    if not settings.auth_enabled:
        return LOCAL_USER
    return request.session.get("user")


async def require_user(request: Request) -> dict:
    """FastAPI dependency. Raises a redirect to login for browser routes."""
    user = current_user(request)
    if user is None:
        # Stash where the user was headed so we can bounce back post-login.
        request.session["next"] = str(request.url.path)
        raise HTTPException(
            status_code=307,
            headers={"Location": "/login"},
        )
    return user
