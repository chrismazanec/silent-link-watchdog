"""OIDC authentication via Authlib, with a guard dependency.

When auth is disabled (``--mock`` or ``AUTH_DISABLED``) the guard lets everyone
through as a single synthetic local user — for the personal prototype on a
trusted box. In a shared deployment, OIDC is required and ``/metrics`` +
``/healthz`` are the only unauthenticated routes.
"""

from __future__ import annotations

import logging

from authlib.integrations.starlette_client import OAuth
from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.exceptions import HTTPException

from .config import Settings

log = logging.getLogger("silentlink.auth")

LOCAL_USER = {"sub": "local", "email": "local@localhost", "name": "Local User"}


def create_oauth(settings: Settings) -> OAuth | None:
    if not settings.auth_enabled:
        return None
    if not settings.oidc_configured:
        # Don't crash at import/startup — the app still serves /healthz and
        # /metrics. Login will return a clear error until OIDC is configured.
        log.warning(
            "OIDC is enabled but not configured (set OIDC_ISSUER/OIDC_CLIENT_ID/"
            "OIDC_CLIENT_SECRET, or AUTH_DISABLED=1 for a trusted local box); "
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
