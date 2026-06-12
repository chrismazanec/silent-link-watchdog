"""FastAPI application: web UI + OIDC + background poller lifecycle.

Routes other than /healthz and /metrics are auth-gated. The poller runs as an
asyncio task started in the lifespan handler.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import alerts, appconfig, auth, db, metrics, models, notify
from .config import Settings, load_settings
from .poller import Poller

log = logging.getLogger("silentlink")

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")

# Settings-form schema: (key, label, kind). kind drives parsing/rendering.
SETTINGS_FIELDS = [
    ("poll_interval_slow", "Slow poll interval (s)", "int"),
    ("poll_interval_fast", "Fast poll interval (s)", "int"),
    ("fast_decay_polls", "Quiet polls before slowing", "int"),
    ("low_balance_tiers", "Low-balance tiers (USD, comma-separated)", "floatlist"),
    ("topup_rearm_delta", "Top-up re-arm margin (USD)", "float"),
    ("spike_drop", "Spike drop threshold (USD)", "float"),
    ("spike_window", "Spike window (s)", "int"),
    ("noise_floor", "FX noise floor (USD)", "float"),
    ("spike_cooldown", "Spike cooldown (s)", "int"),
    ("outage_window", "Outage notify delay (s)", "int"),
    ("expiry_warn_days", "Expiry warning (days before)", "int"),
    ("daily_summary_hour", "Daily summary hour (0-23, blank=off)", "optint"),
    ("ntfy_server", "ntfy server URL", "str"),
    ("ntfy_topic", "ntfy topic", "str"),
    ("ntfy_token", "ntfy bearer token (optional)", "str"),
    ("webhook_url", "Webhook URL (Slack/Discord auto-detected)", "str"),
    ("webhook_token", "Webhook bearer token (generic format only)", "str"),
]


def _flash(request: Request, text: str, level: str = "success") -> None:
    """Queue a toast message; shown on the next rendered page, then cleared."""
    request.session.setdefault("_flash", []).append({"text": text, "level": level})


def _pop_flashes(request: Request) -> list[dict]:
    return request.session.pop("_flash", [])


def _parse_field(kind: str, raw: str):
    raw = (raw or "").strip()
    if kind == "int":
        return int(raw)
    if kind == "float":
        return float(raw)
    if kind == "optint":
        return None if raw == "" else int(raw)
    if kind == "floatlist":
        return sorted({float(x) for x in raw.replace(",", " ").split()}, reverse=True)
    return raw


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    templates = Jinja2Templates(directory=TEMPLATES_DIR)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_db(settings.db_path)
        poller = Poller(settings)
        app.state.poller = poller
        task = asyncio.create_task(poller.run())
        try:
            yield
        finally:
            poller.request_stop()
            try:
                await asyncio.wait_for(task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
            db.close_db()

    app = FastAPI(title="silent.link watchdog", lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(SessionMiddleware, secret_key=settings.cookie_secret, same_site="lax")
    app.state.oauth = auth.create_oauth(settings)

    # --- unauthenticated ops endpoints ------------------------------------

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics_endpoint():
        payload, content_type = metrics.render()
        return Response(content=payload, media_type=content_type)

    @app.get("/favicon.ico")
    async def favicon():
        return Response(status_code=204)

    # --- auth -------------------------------------------------------------

    @app.get("/login")
    async def login(request: Request):
        if not settings.auth_enabled:
            return RedirectResponse("/", status_code=303)
        if settings.auth_mode == "password":
            if not settings.password_configured:
                return PlainTextResponse(
                    "AUTH_MODE=password but no password is set. Set AUTH_PASSWORD "
                    "or AUTH_PASSWORD_HASH (see `python -m app --hash-password`).",
                    status_code=503,
                )
            return templates.TemplateResponse(request, "login.html", {"error": None, "user": None})
        if request.app.state.oauth is None:
            return PlainTextResponse(
                "OIDC is not configured. Set OIDC_ISSUER/OIDC_CLIENT_ID/"
                "OIDC_CLIENT_SECRET, or pick another AUTH_MODE (password | none).",
                status_code=503,
            )
        redirect_uri = request.url_for("auth_callback")
        return await request.app.state.oauth.oidc.authorize_redirect(request, redirect_uri)

    @app.post("/login")
    async def login_post(request: Request, password: str = Form("")):
        if settings.auth_mode != "password":
            return RedirectResponse("/login", status_code=303)
        if settings.password_configured and auth.verify_password(password, settings):
            request.session["user"] = {"sub": "local-admin", "name": "Admin"}
            nxt = request.session.pop("next", "/")
            return RedirectResponse(nxt, status_code=303)
        await asyncio.sleep(0.5)  # damp online brute-force attempts
        return templates.TemplateResponse(
            request, "login.html", {"error": "Wrong password.", "user": None}, status_code=401,
        )

    @app.get("/auth/callback", name="auth_callback")
    async def auth_callback(request: Request):
        oauth = request.app.state.oauth
        try:
            token = await oauth.oidc.authorize_access_token(request)
        except Exception as e:  # noqa: BLE001
            log.warning("oidc callback failed: %s", e)
            return PlainTextResponse("Authentication failed.", status_code=401)
        userinfo = token.get("userinfo")
        request.session["user"] = dict(userinfo) if userinfo else {"sub": "unknown"}
        nxt = request.session.pop("next", "/")
        return RedirectResponse(nxt, status_code=303)

    @app.get("/logout")
    async def logout(request: Request):
        request.session.pop("user", None)
        return RedirectResponse("/", status_code=303)

    # --- dashboard --------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request, user: dict = Depends(auth.require_user)):
        sims = []
        for sim in models.list_sims():
            latest = models.latest_balance(sim["id"])
            hist = models.history(sim["id"], limit=60)
            sims.append({
                "row": sim,
                "latest": latest,
                "balance": round(latest["balance_raw"], 2) if latest else None,
                "spark": _sparkline([h["balance_raw"] for h in hist]),
                "state": models.get_alert_state(sim["id"]),
            })
        poller = request.app.state.poller
        next_at = poller.next_poll_at
        next_poll_in = max(0, int(round(next_at - time.time()))) if next_at else None
        interval = poller.current_interval
        cadence = f"{interval // 60} min" if interval >= 60 else f"{interval} s"
        return templates.TemplateResponse(request, "dashboard.html", {
            "sims": sims, "events": models.recent_events(25), "user": user,
            "flashes": _pop_flashes(request),
            "next_poll_in": next_poll_in, "cadence": cadence,
        })

    # --- SIM management ---------------------------------------------------

    @app.get("/sims", response_class=HTMLResponse)
    async def sims_page(request: Request, user: dict = Depends(auth.require_user)):
        return templates.TemplateResponse(request, "sims.html", {
            "sims": models.list_sims(), "user": user,
            "flashes": _pop_flashes(request),
        })

    @app.post("/sims")
    async def add_sim(request: Request, name: str = Form(...), token: str = Form(...),
                      user: dict = Depends(auth.require_user)):
        name, token = name.strip(), token.strip()
        if name and token:
            models.add_sim(name, token)
            request.app.state.poller.poll_now()
            _flash(request, f"SIM “{name}” added — polling now.")
        else:
            _flash(request, "Name and token are both required.", "error")
        return RedirectResponse("/sims", status_code=303)

    @app.post("/sims/{sim_id}/delete")
    async def delete_sim(request: Request, sim_id: int, user: dict = Depends(auth.require_user)):
        sim = models.get_sim(sim_id)
        models.delete_sim(sim_id)
        if sim:
            _flash(request, f"SIM “{sim['name']}” deleted.")
        return RedirectResponse("/sims", status_code=303)

    @app.post("/sims/{sim_id}/toggle")
    async def toggle_sim(request: Request, sim_id: int, user: dict = Depends(auth.require_user)):
        sim = models.get_sim(sim_id)
        if sim:
            now_enabled = not sim["enabled"]
            models.set_sim_enabled(sim_id, now_enabled)
            _flash(request, f"SIM “{sim['name']}” {'enabled' if now_enabled else 'disabled'}.")
        return RedirectResponse("/sims", status_code=303)

    # --- settings ---------------------------------------------------------

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, user: dict = Depends(auth.require_user)):
        cfg = appconfig.as_dict()
        fields = []
        for key, label, kind in SETTINGS_FIELDS:
            val = cfg.get(key)
            if kind == "floatlist":
                shown = ", ".join(str(x) for x in val)
            elif kind == "optint":
                shown = "" if val is None else str(val)
            else:
                shown = "" if val is None else str(val)
            fields.append({"key": key, "label": label, "kind": kind, "value": shown})
        return templates.TemplateResponse(request, "settings.html", {
            "fields": fields, "user": user,
            "flashes": _pop_flashes(request),
        })

    @app.post("/settings")
    async def save_settings(request: Request, user: dict = Depends(auth.require_user)):
        form = await request.form()
        errors = []
        for key, label, kind in SETTINGS_FIELDS:
            if key not in form:
                continue
            try:
                appconfig.set(key, _parse_field(kind, form[key]))
            except (ValueError, TypeError):
                errors.append(label)
        # restart not needed; poller reads config fresh each tick.
        request.app.state.poller.poll_now()
        if errors:
            _flash(request, "Couldn’t parse: " + ", ".join(errors) + ". Other changes saved.", "error")
        else:
            _flash(request, "Settings saved.")
        return RedirectResponse("/settings", status_code=303)

    @app.post("/poll-now")
    async def poll_now(request: Request, user: dict = Depends(auth.require_user)):
        request.app.state.poller.poll_now()
        _flash(request, "Polling now — refresh in a moment to see updated balances.", "info")
        return RedirectResponse("/", status_code=303)

    @app.post("/test-notify")
    async def test_notify(request: Request, user: dict = Depends(auth.require_user)):
        result = await notify.send(
            "silent.link watchdog: test", "If you can read this, notifications are wired up.",
            priority="default", tags=["bell"],
        )
        models.log_event(None, "summary", "Test notification",
                         "sent" if result.sent else f"failed: {result.detail}", "default")
        if result.sent:
            _flash(request, "Test notification sent — check your ntfy app.")
        else:
            _flash(request, f"Test notification failed: {result.detail}", "error")
        return RedirectResponse("/", status_code=303)

    return app


def _sparkline(values: list[float], width: int = 240, height: int = 40) -> str:
    """Render balance history as an inline SVG polyline (no JS)."""
    pts = [v for v in values if v is not None]
    if len(pts) < 2:
        return ""
    lo, hi = min(pts), max(pts)
    span = (hi - lo) or 1.0
    n = len(pts)
    coords = []
    for i, v in enumerate(pts):
        x = i / (n - 1) * (width - 4) + 2
        y = height - 2 - (v - lo) / span * (height - 4)
        coords.append(f"{x:.1f},{y:.1f}")
    points = " ".join(coords)
    return (
        f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'class="spark" preserveAspectRatio="none">'
        f'<polyline points="{points}" fill="none" stroke="currentColor" '
        f'stroke-width="1.5" /></svg>'
    )


# Module-level app for `uvicorn app.main:app`.
app = create_app()
