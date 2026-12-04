"""FastAPI application: web UI + OIDC + background poller lifecycle.

Routes other than /healthz and /metrics are auth-gated. The poller runs as an
asyncio task started in the lifespan handler.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as _dt
import io
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

import httpx
import qrcode
import qrcode.image.svg

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import alerts, appconfig, auth, db, metrics, models, notify, silentlink
from .config import Settings, load_settings
from .poller import Poller
from .silentlink import AuthError, SilentLinkError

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
    ("daily_summary_time", "Daily summary time (HH:MM UTC, blank=off)", "time"),
    ("ntfy_server", "ntfy server URL", "str"),
    ("ntfy_topic", "ntfy topic", "str"),
    ("ntfy_token", "ntfy bearer token (optional)", "str"),
    ("webhook_url", "Webhook URL (Slack/Discord auto-detected)", "str"),
    ("webhook_token", "Webhook bearer token (generic format only)", "str"),
]

# Grouped settings schema for the redesigned settings page.
# (key, label, kind, group, placeholder, hint)
SETTINGS_FIELDS_GROUPED = [
    ("ntfy_server",        "ntfy server",               "str",       "notify",     "https://ntfy.sh",        "The ntfy server to push alerts to. Use https://ntfy.sh or your own."),
    ("ntfy_topic",         "ntfy topic",                "str",       "notify",     "",                       None),  # special rendering in template
    ("ntfy_token",         "ntfy bearer token",         "str",       "notify",     "(optional)",             "Only needed for protected topics. Stored as a secret."),
    ("webhook_url",        "Webhook URL",               "str",       "notify",     "(Slack/Discord/generic)", "Slack, Discord, or any generic JSON webhook. Leave blank to disable."),
    ("webhook_token",      "Webhook bearer token",      "str",       "notify",     "(optional)",             "Bearer token for generic webhooks (not needed for Slack/Discord)."),
    ("pushover_api_token", "Pushover API token",        "str",       "notify",     "from pushover.net/apps",  "Application token for your Pushover app. Leave blank to disable."),
    ("pushover_user_key",  "Pushover user key",         "str",       "notify",     "from pushover.net",       "Your Pushover user (or group) key."),
    ("daily_summary_time", "Daily summary time",        "time",      "notify",     "09:00",                  "Send a daily balance summary at this time. Leave off to disable."),
    ("daily_summary_tz",   "Daily summary timezone",    "tz",        "notify",     "",                       "IANA timezone the summary time is read in. Auto-detected from your browser."),
    ("low_balance_tiers",  "Alert tiers (USD)",         "floatlist", "thresholds", "3.0, 2.0, 1.0, 0.5, 0.25, 0.1", "Comma-separated USD thresholds. An alert fires when balance drops below each one. Re-arms after a top-up."),
    ("topup_rearm_delta",  "Top-up re-arm margin (USD)","float",     "thresholds", "0.10",                   "Minimum balance increase to count as a top-up and re-arm fired alert tiers."),
    ("poll_interval_slow", "Slow poll interval (s)",    "int",       "poll",       "900",                    "How often to check when the balance isn't changing. Default 900s = 15 min."),
    ("poll_interval_fast", "Fast poll interval (s)",    "int",       "poll",       "60",                     "How often to check right after usage is detected. Default 60s = 1 min."),
    ("fast_decay_polls",   "Quiet polls before slowing","int",       "poll",       "3",                      "Number of consecutive unchanged polls before returning to the slow rate."),
    ("spike_drop",         "Spike drop threshold (USD)","float",     "spike",      "0.5",                    "A single-poll drop this large triggers a spike alert. Default $0.50."),
    ("spike_window",       "Spike window (s)",          "int",       "spike",      "900",                    "Look back this many seconds when checking for a spike. Default 900s."),
    ("noise_floor",        "FX noise floor (USD)",      "float",     "spike",      "0.02",                   "Ignore balance changes smaller than this — they're FX reconversion noise. Default $0.02."),
    ("spike_cooldown",     "Spike cooldown (s)",        "int",       "spike",      "1800",                   "Minimum time between spike alerts per SIM. Default 1800s = 30 min."),
    ("outage_window",      "Outage notify delay (s)",   "int",       "outage",     "600",                    "Alert once a silent.link API outage persists this long. Default 600s = 10 min."),
    ("expiry_warn_days",   "Expiry warning (days)",     "int",       "outage",     "7",                      "Alert this many days before the SIM's paid-through date expires."),
]

# Recommended values for single-value numeric fields, rendered as click-to-fill
# buttons under the input. (native value, human label) — the label teaches the
# unit (e.g. 900 → "15 min") while the value written matches what the parser reads.
SETTINGS_PRESETS = {
    "poll_interval_slow": [(300, "5 min"), (900, "15 min"), (1800, "30 min"), (3600, "1 h")],
    "poll_interval_fast": [(30, "30 s"), (60, "1 min"), (120, "2 min"), (300, "5 min")],
    "fast_decay_polls":   [(2, "2"), (3, "3"), (5, "5"), (10, "10")],
    "spike_drop":         [(0.25, "$0.25"), (0.5, "$0.50"), (1.0, "$1"), (2.0, "$2")],
    "spike_window":       [(300, "5 min"), (900, "15 min"), (1800, "30 min")],
    "noise_floor":        [(0.01, "$0.01"), (0.02, "$0.02"), (0.05, "$0.05")],
    "spike_cooldown":     [(900, "15 min"), (1800, "30 min"), (3600, "1 h")],
    "outage_window":      [(300, "5 min"), (600, "10 min"), (1800, "30 min")],
    "expiry_warn_days":   [(3, "3 days"), (7, "7 days"), (14, "14 days"), (30, "30 days")],
    "topup_rearm_delta":  [(0.05, "$0.05"), (0.10, "$0.10"), (0.25, "$0.25")],
}

# One-click starter sets for the low-balance tier editor. (name, [tiers desc]).
TIER_PRESETS = [
    ("Frequent", [5.0, 3.0, 2.0, 1.0, 0.5, 0.25, 0.1]),
    ("Balanced", [3.0, 2.0, 1.0, 0.5, 0.25, 0.1]),
    ("Minimal",  [1.0, 0.5, 0.1]),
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
    if kind == "time":
        if raw == "":
            return ""  # disabled
        hh, mm = (int(x) for x in raw.split(":"))  # ValueError on bad shape
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("time out of range")
        return f"{hh:02d}:{mm:02d}"
    if kind == "tz":
        if raw == "":
            return ""  # auto / UTC fallback
        try:
            ZoneInfo(raw)
        except Exception as e:  # unknown zone, bad key, missing tzdata
            raise ValueError("unknown timezone") from e
        return raw
    if kind == "floatlist":
        return sorted({float(x) for x in raw.replace(",", " ").split()}, reverse=True)
    return raw


def _parse_amount(raw: str) -> float:
    """Parse a USD amount from form input ('5', '5.50', '$5'). Raises ValueError
    on anything non-positive or unparseable."""
    cleaned = (raw or "").strip().lstrip("$").replace(",", "").strip()
    amount = float(cleaned)
    if amount <= 0:
        raise ValueError("amount must be positive")
    return round(amount, 2)


# Human-friendly labels for silent.link invoice statuses.
# Per-method variants are applied in JS / template where the payment method is known.
# These are the generic (method-unknown) fallbacks used by _status_json and the
# invoice page initial render.
TOPUP_STATUS_LABEL = {
    "New": "Waiting for payment — not received yet",
    "Processing": "Payment received — waiting for blockchain confirmation (~10–60 min)",
    "Settled": "Paid ✓",
    "Complete": "Paid ✓",
    "Confirmed": "Paid ✓",
    "Expired": "Expired (unpaid)",
    "Invalid": "Invalid / failed",
}

# Per-method copy overrides for states where the method changes the expectation.
# method -> status -> label
TOPUP_STATUS_LABEL_BY_METHOD: dict[str, dict[str, str]] = {
    "BTC-LN": {
        "New": "Waiting for your Lightning payment — instant once paid",
        "Processing": "Paid ✓",   # Lightning has no on-chain confirmation window
        "Settled": "Paid ✓",
    },
    "BTC-CHAIN": {
        "New": "Waiting for your Bitcoin payment — may take a few minutes to appear after sending",
        "Processing": "Payment received — waiting for blockchain confirmation (~10–60 min)",
        "Settled": "Paid ✓",
    },
    "XMR-CHAIN": {
        "New": "Waiting for your Monero payment — may take a few minutes to appear after sending",
        "Processing": "Payment received — waiting for blockchain confirmation (~10–60 min)",
        "Settled": "Paid ✓",
    },
}

_ALLOWED_QR_METHODS = {"BTC-LN", "BTC-CHAIN", "XMR-CHAIN"}
_BTCPAY_BASE = "https://processor.silent.link"
_QR_TTL = 300.0  # seconds; Lightning bolt11s are valid for the invoice lifetime (2 h)
# (topup_id, method) -> (svg_bytes, payment_uri, expires_at)
_qr_cache: dict[tuple[int, str], tuple[bytes, str, float]] = {}

_LOGO_TEXT: dict[str, tuple[str, str]] = {  # text fallback: method -> (bg_color, symbol)
    "BTC-CHAIN": ("#F7931A", "₿"),
    "BTC-LN":    ("#7C3AED", "⚡"),
    "XMR-CHAIN": ("#F26822", "M"),
}
_PAYMENT_LABEL: dict[str, str] = {
    "BTC-LN":    "Lightning invoice",
    "BTC-CHAIN": "Bitcoin address",
    "XMR-CHAIN": "Monero address",
}
_logo_svgs: dict[str, str] = {}  # method -> SVG string, fetched lazily from processor.silent.link


def _make_qr_svg(data: str, method: str = "") -> bytes:
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, border=4)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode()

    vb = re.search(r'viewBox="0 0 (\S+) (\S+)"', svg)
    if not vb:
        return svg.encode()
    w, h = float(vb.group(1)), float(vb.group(2))
    cx, cy, r = w / 2, h / 2, min(w, h) * 0.09

    logo_svg = _logo_svgs.get(method)
    if logo_svg:
        b64 = base64.b64encode(logo_svg.encode()).decode()
        patch = (
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r*1.3:.1f}" fill="#ffffff"/>'
            f'<clipPath id="lcp">'
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}"/>'
            f'</clipPath>'
            f'<image href="data:image/svg+xml;base64,{b64}"'
            f' x="{cx-r:.1f}" y="{cy-r:.1f}" width="{r*2:.1f}" height="{r*2:.1f}"'
            f' clip-path="url(#lcp)"/>'
        )
    else:
        cfg = _LOGO_TEXT.get(method)
        if not cfg:
            return svg.encode()
        color, sym = cfg
        patch = (
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r*1.3:.1f}" fill="#ffffff"/>'
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{color}"/>'
            f'<text x="{cx:.1f}" y="{cy:.1f}" font-family="sans-serif" font-weight="bold"'
            f' font-size="{r*1.15:.1f}" fill="#ffffff"'
            f' text-anchor="middle" dominant-baseline="central">{sym}</text>'
        )

    return svg.replace("</svg>", patch + "\n</svg>").encode()


async def _fetch_payment_info(
    invoice_id: str, method: str, proxy: str | None
) -> tuple[bytes, str]:
    """Return (qr_svg, display_uri). Raises on network/BTCPay error."""
    url = f"{_BTCPAY_BASE}/i/{invoice_id}/status?paymentMethodId={method}"
    async with httpx.AsyncClient(proxy=proxy, timeout=15.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()

    # Fetch the coin logo from processor.silent.link if we don't have it yet.
    # cryptoImage is already in the status response so there's no extra round-trip.
    if method not in _logo_svgs:
        img_path = data.get("cryptoImage", "")
        if img_path:
            try:
                async with httpx.AsyncClient(proxy=proxy, timeout=10.0) as client:
                    lr = await client.get(f"{_BTCPAY_BASE}{img_path}")
                    lr.raise_for_status()
                    _logo_svgs[method] = lr.text
            except Exception:
                pass  # falls back to text symbol in _make_qr_svg

    uri_display = data.get("invoiceBitcoinUrl", "")
    uri_qr = data.get("invoiceBitcoinUrlQR") or uri_display
    if not uri_qr:
        raise ValueError("no payment URI in BTCPay response")
    return _make_qr_svg(uri_qr, method), uri_display


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    templates = Jinja2Templates(directory=TEMPLATES_DIR)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_db(settings.db_path)
        appconfig.migrate()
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
        from . import appconfig as _appconfig
        tiers = list(_appconfig.get("low_balance_tiers") or [3.0, 2.0, 1.0, 0.5, 0.25, 0.1])
        tiers_sorted = sorted(tiers, reverse=True)

        sims = []
        for sim in models.list_sims():
            latest = models.latest_balance(sim["id"])
            hist = models.history(sim["id"], limit=60)
            balance = round(latest["balance_raw"], 2) if latest else None

            # Find highest tier <= current balance (the "next alarm" tier)
            tier_line = None
            if balance is not None:
                for t in tiers_sorted:
                    if t <= balance:
                        tier_line = t
                        break

            sims.append({
                "row": sim,
                "latest": latest,
                "balance": balance,
                "spark": _sparkline([h["balance_raw"] for h in hist], tier_line=tier_line),
                "state": models.get_alert_state(sim["id"]),
                "burn_rate": _burn_rate(sim["id"]),
                "health": _sim_health(balance, tiers_sorted),
            })

        poller = request.app.state.poller
        next_at = poller.next_poll_at
        next_poll_in = max(0, int(round(next_at - time.time()))) if next_at else None
        interval = poller.current_interval
        cadence = f"{interval // 60} min" if interval >= 60 else f"{interval} s"

        # No-channel detection
        ntfy_configured = bool(
            (_appconfig.get("ntfy_server") or "").strip()
            and (_appconfig.get("ntfy_topic") or "").strip()
        )
        webhook_configured = bool((_appconfig.get("webhook_url") or "").strip())
        pushover_configured = bool(
            (_appconfig.get("pushover_api_token") or "").strip()
            and (_appconfig.get("pushover_user_key") or "").strip()
        )
        no_channel = not ntfy_configured and not webhook_configured and not pushover_configured

        # last_poll_at: most recent polled_at from any sim's latest balance
        last_poll_at = None
        for s_data in sims:
            if s_data.get("latest"):
                lp = s_data["latest"]["polled_at"]
                if lp and (last_poll_at is None or lp > last_poll_at):
                    last_poll_at = lp

        # Events with relative time
        now_utc = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
        events_with_rel = []
        for e in models.recent_events(25):
            e_dict = dict(e)
            try:
                evt_time = _dt.datetime.fromisoformat(e_dict["created_at"].replace("Z", ""))
                diff = int((now_utc - evt_time).total_seconds())
                if diff < 60:
                    rel = "just now"
                elif diff < 3600:
                    rel = f"{diff // 60}m ago"
                elif diff < 86400:
                    rel = f"{diff // 3600}h ago"
                else:
                    rel = f"{diff // 86400}d ago"
            except Exception:
                rel = e_dict.get("created_at", "—")
            e_dict["rel_time"] = rel
            events_with_rel.append(e_dict)

        return templates.TemplateResponse(request, "dashboard.html", {
            "sims": sims, "events": events_with_rel, "user": user,
            "flashes": _pop_flashes(request),
            "next_poll_in": next_poll_in, "cadence": cadence,
            "no_channel": no_channel, "last_poll_at": last_poll_at,
            "tiers": tiers_sorted,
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
        for key, label, kind, group, placeholder, hint in SETTINGS_FIELDS_GROUPED:
            val = cfg.get(key)
            if kind == "floatlist":
                shown = ", ".join(str(x) for x in val)
            elif kind == "optint":
                shown = "" if val is None else str(val)
            else:
                shown = "" if val is None else str(val)
            fields.append({"key": key, "label": label, "kind": kind, "group": group,
                           "value": shown, "placeholder": placeholder, "hint": hint,
                           "presets": SETTINGS_PRESETS.get(key)})
        # Webhook format is auto-detected from the URL; pass the current detection
        # so the channel picker can preselect the right box (defaults to generic).
        webhook_url = (cfg.get("webhook_url") or "").strip()
        webhook_kind = notify.webhook_format(webhook_url) if webhook_url else "generic"
        return templates.TemplateResponse(request, "settings.html", {
            "fields": fields,
            "fields_by_key": {f["key"]: f for f in fields},
            "webhook_kind": webhook_kind,
            "tier_presets": TIER_PRESETS,
            "user": user,
            "flashes": _pop_flashes(request),
        })

    @app.post("/settings")
    async def save_settings(request: Request, user: dict = Depends(auth.require_user)):
        form = await request.form()
        errors = []
        for key, label, kind, group, placeholder, hint in SETTINGS_FIELDS_GROUPED:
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

    @app.post("/settings/save")
    async def save_settings_field(request: Request, user: dict = Depends(auth.require_user)):
        """Auto-save endpoint: persists whichever known fields are present and
        returns JSON so the settings page can save inline without a reload."""
        form = await request.form()
        known = {key: kind for key, _, kind, *_ in SETTINGS_FIELDS_GROUPED}
        saved, errors = [], {}
        for key, raw in form.items():
            if key not in known:
                continue  # ignore UI-only inputs (e.g. the webhook-kind picker)
            try:
                appconfig.set(key, _parse_field(known[key], raw))
                saved.append(key)
            except (ValueError, TypeError):
                errors[key] = "Invalid value"
        if saved:
            request.app.state.poller.poll_now()  # poller reads config fresh each tick
        return JSONResponse({"ok": not errors, "saved": saved, "errors": errors})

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
        now_str = _dt.datetime.now(_dt.timezone.utc).strftime("%H:%M")
        msg = (f"Test notification sent ✓ {now_str} — check your ntfy app."
               if result.sent else f"Test notification failed: {result.detail}")
        if request.headers.get("x-requested-with") == "fetch":
            return JSONResponse({"ok": result.sent, "message": msg})
        _flash(request, msg, "success" if result.sent else "error")
        return RedirectResponse("/", status_code=303)

    # --- top-ups ----------------------------------------------------------

    @app.get("/sims/{sim_id}/topup", response_class=HTMLResponse)
    async def topup_form(request: Request, sim_id: int, user: dict = Depends(auth.require_user)):
        sim = models.get_sim(sim_id)
        if sim is None:
            _flash(request, "SIM not found.", "error")
            return RedirectResponse("/sims", status_code=303)
        # Best-effort network fee note; never block the form on it.
        fee = None
        try:
            async with silentlink.make_client(settings) as client:
                fee = (await client.get_fee()).get("fee")
        except Exception:  # noqa: BLE001 — fee note is best-effort, never blocks
            fee = None
        return templates.TemplateResponse(request, "topup.html", {
            "sim": sim, "fee": fee, "user": user,
            "topups": models.topups_for_sim(sim_id),
            "status_label": TOPUP_STATUS_LABEL,
            "flashes": _pop_flashes(request),
        })

    @app.post("/sims/{sim_id}/topup")
    async def topup_create(request: Request, sim_id: int, amount: str = Form(...),
                           user: dict = Depends(auth.require_user)):
        wants_json = "application/json" in request.headers.get("accept", "")
        sim = models.get_sim(sim_id)
        if sim is None:
            if wants_json:
                return JSONResponse({"error": "SIM not found."}, status_code=404)
            _flash(request, "SIM not found.", "error")
            return RedirectResponse("/sims", status_code=303)
        back = f"/sims/{sim_id}/topup"
        try:
            amount_usd = _parse_amount(amount)
        except ValueError:
            if wants_json:
                return JSONResponse({"error": "Enter a positive dollar amount, e.g. 5 or 5.50."}, status_code=422)
            _flash(request, "Enter a positive dollar amount, e.g. 5 or 5.50.", "error")
            return RedirectResponse(back, status_code=303)

        try:
            async with silentlink.make_client(settings) as client:
                imsi = sim["imsi"]
                if not imsi:
                    # Resolve the IMSI on the fly (uses the token server-side only)
                    # so a freshly-added SIM can be topped up without polling first.
                    order = await client.get_order(sim["token"])
                    imsi = order.imsi
                    models.update_sim_meta(
                        sim_id, imsi=order.imsi, plan_name=order.plan_name,
                        paidby=order.paidby, activated=order.activated,
                    )
                invoice = await client.create_topup(imsi, amount_usd)
        except AuthError:
            metrics.topups_total.labels(outcome="failed").inc()
            msg = "The silent.link token was rejected — can't resolve the IMSI to top up."
            if wants_json:
                return JSONResponse({"error": msg}, status_code=502)
            _flash(request, msg, "error")
            return RedirectResponse(back, status_code=303)
        except SilentLinkError as e:
            metrics.topups_total.labels(outcome="failed").inc()
            if wants_json:
                return JSONResponse({"error": f"Could not create the top-up invoice: {e}"}, status_code=502)
            _flash(request, f"Could not create the top-up invoice: {e}", "error")
            return RedirectResponse(back, status_code=303)

        topup_id = models.create_topup(
            sim_id, invoice_id=invoice.invoice_id, amount_usd=amount_usd,
            currency=invoice.currency or "USD", status=invoice.status,
            checkout_link=invoice.checkout_link,
        )
        metrics.topups_total.labels(outcome="created").inc()
        if wants_json:
            return JSONResponse({
                "topup_id": topup_id,
                "checkout_link": invoice.checkout_link,
                "amount_usd": amount_usd,
                "status": invoice.status,
                "label": TOPUP_STATUS_LABEL.get(invoice.status, invoice.status),
            })
        return RedirectResponse(f"/topups/{topup_id}", status_code=303)

    @app.get("/topups/{topup_id}", response_class=HTMLResponse)
    async def topup_invoice(request: Request, topup_id: int, user: dict = Depends(auth.require_user)):
        topup = models.get_topup(topup_id)
        if topup is None:
            _flash(request, "Top-up not found.", "error")
            return RedirectResponse("/sims", status_code=303)
        paid = topup["status"] in models.TOPUP_PAID
        dead = topup["status"] in models.TOPUP_DEAD
        confirming = topup["status"] in models.TOPUP_CONFIRMING
        return templates.TemplateResponse(request, "invoice.html", {
            "topup": topup, "user": user,
            "label": TOPUP_STATUS_LABEL.get(topup["status"], topup["status"]),
            "paid": paid, "dead": dead, "confirming": confirming,
            "done": paid or dead,
            "flashes": _pop_flashes(request),
        })

    @app.get("/topups/{topup_id}/status")
    async def topup_status(request: Request, topup_id: int, user: dict = Depends(auth.require_user)):
        topup = models.get_topup(topup_id)
        if topup is None:
            return Response(status_code=404)
        prev = topup["status"]
        # Once fully settled or dead, don't keep hitting the API.
        # "Processing" is NOT terminal — keep polling until Settled/Expired/Invalid.
        if prev in models.TOPUP_PAID or prev in models.TOPUP_DEAD:
            return _status_json(prev)

        try:
            async with silentlink.make_client(settings) as client:
                status = await client.invoice_status(topup["invoice_id"])
        except (SilentLinkError, AuthError):
            # Transient: report the last known status, let the client retry.
            return _status_json(prev)

        newly_paid = status in models.TOPUP_PAID and prev not in models.TOPUP_PAID
        models.update_topup_status(topup_id, status, settled=newly_paid)
        if newly_paid:
            metrics.topups_total.labels(outcome="settled").inc()
            # Log it for the dashboard and trigger a balance refresh. We don't
            # manually re-arm the low-balance ladder — the engine re-arms once
            # the higher balance lands (avoids a spurious immediate re-alert).
            models.log_event(
                topup["sim_id"], "topup", f"{topup['sim_name']}: top-up paid",
                f"${topup['amount_usd']:.2f} top-up confirmed. Balance will refresh shortly.",
                "default",
            )
            request.app.state.poller.poll_now()
        return _status_json(status)

    async def _cached_payment_info(
        topup_id: int, invoice_id: str, method: str
    ) -> tuple[bytes, str] | None:
        now = time.monotonic()
        key = (topup_id, method)
        entry = _qr_cache.get(key)
        if entry and entry[2] > now:
            return entry[0], entry[1]
        try:
            svg, uri = await _fetch_payment_info(invoice_id, method, settings.silentlink_proxy or None)
            _qr_cache[key] = (svg, uri, now + _QR_TTL)
            return svg, uri
        except Exception:
            return None

    @app.get("/topups/{topup_id}/qr")
    async def topup_qr(request: Request, topup_id: int, method: str = "BTC-LN",
                       user: dict = Depends(auth.require_user)):
        if method not in _ALLOWED_QR_METHODS:
            return Response(status_code=400)
        topup = models.get_topup(topup_id)
        if topup is None:
            return Response(status_code=404)
        now = time.monotonic()
        key = (topup_id, method)
        cached = _qr_cache.get(key)
        hit = cached and cached[2] > now
        result = await _cached_payment_info(topup_id, topup["invoice_id"], method)
        if result is None:
            return Response(status_code=502)
        svg, _ = result
        ttl = int(_qr_cache[key][2] - time.monotonic())
        return Response(content=svg, media_type="image/svg+xml",
                        headers={"Cache-Control": f"max-age={max(ttl, 0)}",
                                 "X-Cache": "HIT" if hit else "MISS"})

    @app.get("/topups/{topup_id}/payment-uri")
    async def topup_payment_uri(request: Request, topup_id: int, method: str = "BTC-LN",
                                user: dict = Depends(auth.require_user)):
        if method not in _ALLOWED_QR_METHODS:
            return JSONResponse({"error": "invalid method"}, status_code=400)
        topup = models.get_topup(topup_id)
        if topup is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        result = await _cached_payment_info(topup_id, topup["invoice_id"], method)
        if result is None:
            return JSONResponse({"error": "could not fetch payment info"}, status_code=502)
        _, uri = result
        return JSONResponse({"uri": uri, "label": _PAYMENT_LABEL.get(method, method)})

    return app


def _status_json(status: str) -> Response:
    body = {
        "status": status,
        "label": TOPUP_STATUS_LABEL.get(status, status),
        "paid": status in models.TOPUP_PAID,
        "confirming": status in models.TOPUP_CONFIRMING,
        "dead": status in models.TOPUP_DEAD,
        # Per-method labels are available for the JS layer to use when it knows the method.
        "labels_by_method": {
            method: overrides.get(status, TOPUP_STATUS_LABEL.get(status, status))
            for method, overrides in TOPUP_STATUS_LABEL_BY_METHOD.items()
        },
    }
    return Response(content=json.dumps(body), media_type="application/json")


def _sparkline(values: list[float], width: int = 600, height: int = 54, tier_line: float | None = None) -> str:
    """Render balance history as an inline SVG instrument trace (no JS).

    Draws a filled area under a 7-day balance trace: a shaded region
    (``.spark-fill``), the trace line (``.spark-line``), a marker on the latest
    reading (``.spark-dot``), a static '7d' range label (``.spark-label``), and,
    when ``tier_line`` (a USD threshold) is given, a dashed reference line at
    that level (``.spark-tier``). All colours come from the stylesheet so the
    trace tracks light/dark; the SVG is decorative (aria-hidden) because the
    balance figure and burn-rate row carry the same information as text.
    """
    pts = [v for v in values if v is not None]
    if len(pts) < 2:
        return ""
    lo, hi = min(pts), max(pts)
    # If tier_line is set and extends the range, include it in scaling.
    if tier_line is not None:
        lo = min(lo, tier_line)
        hi = max(hi, tier_line)
    span = (hi - lo) or 1.0
    n = len(pts)
    pad = 3
    xy = []
    for i, v in enumerate(pts):
        x = pad + i / (n - 1) * (width - 2 * pad)
        y = height - pad - (v - lo) / span * (height - 2 * pad)
        xy.append((x, y))
    line_pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
    # Area polygon: drop from the first point to the baseline, trace the curve,
    # then drop from the last point back to the baseline and close.
    area_pts = f"{xy[0][0]:.1f},{height:.1f} {line_pts} {xy[-1][0]:.1f},{height:.1f}"

    extras = ""
    if tier_line is not None:
        ty = height - pad - (tier_line - lo) / span * (height - 2 * pad)
        extras += f'<line class="spark-tier" x1="{pad}" y1="{ty:.1f}" x2="{width - pad}" y2="{ty:.1f}"/>'
    lx, ly = xy[-1]
    extras += f'<circle class="spark-dot" cx="{lx:.1f}" cy="{ly:.1f}" r="3.5"/>'
    extras += f'<text class="spark-label" x="{pad + 2}" y="{height - pad - 1}">7d</text>'

    return (
        f'<svg viewBox="0 0 {width} {height}" class="spark" preserveAspectRatio="none" '
        f'role="img" aria-hidden="true">'
        f'<polygon class="spark-fill" points="{area_pts}"/>'
        f'<polyline class="spark-line" points="{line_pts}"/>'
        f'{extras}</svg>'
    )


def _burn_rate(sim_id: int) -> dict:
    """Compute a robust burn-rate estimate for a SIM over the last 7 days.

    Returns a dict with keys: label, confident, rate_per_day.
    """
    from . import appconfig as _appconfig  # local import to avoid circular

    rows = models.history_since(sim_id, 7 * 24 * 3600)
    noise_floor = float(_appconfig.get("noise_floor") or 0.02)

    if len(rows) < 4:
        return {"label": "not enough data", "confident": False, "rate_per_day": None}

    # Filter: keep only rows at least 5 minutes apart
    filtered = [rows[0]]
    for r in rows[1:]:
        # polled_at is a string; compare as epoch via datetime
        try:
            prev_t = _dt.datetime.fromisoformat(str(filtered[-1]["polled_at"]).replace("Z", ""))
            curr_t = _dt.datetime.fromisoformat(str(r["polled_at"]).replace("Z", ""))
            if (curr_t - prev_t).total_seconds() >= 300:
                filtered.append(r)
        except Exception:
            filtered.append(r)

    if len(filtered) < 4:
        return {"label": "not enough data", "confident": False, "rate_per_day": None}

    # Find first and last points at least 2 hours apart
    first = filtered[0]
    last = None
    for r in reversed(filtered):
        try:
            t_first = _dt.datetime.fromisoformat(str(first["polled_at"]).replace("Z", ""))
            t_r = _dt.datetime.fromisoformat(str(r["polled_at"]).replace("Z", ""))
            if (t_r - t_first).total_seconds() >= 7200:
                last = r
                break
        except Exception:
            pass

    if last is None:
        return {"label": "not enough data", "confident": False, "rate_per_day": None}

    balance_start = float(first["balance_raw"])
    balance_end = float(last["balance_raw"])
    total_drop = balance_start - balance_end

    # Balance went up overall — likely a top-up
    if total_drop < 0:
        return {"label": "idle", "confident": False, "rate_per_day": None}

    # Drop is below noise floor
    if total_drop < noise_floor:
        return {"label": "idle", "confident": False, "rate_per_day": None}

    try:
        t_first = _dt.datetime.fromisoformat(str(first["polled_at"]).replace("Z", ""))
        t_last = _dt.datetime.fromisoformat(str(last["polled_at"]).replace("Z", ""))
        elapsed_secs = (t_last - t_first).total_seconds()
    except Exception:
        return {"label": "not enough data", "confident": False, "rate_per_day": None}

    if elapsed_secs <= 0:
        return {"label": "not enough data", "confident": False, "rate_per_day": None}

    rate_per_second = total_drop / elapsed_secs
    rate_per_day = rate_per_second * 86400

    # Get current balance from the last row in history
    current_balance = float(filtered[-1]["balance_raw"])
    if rate_per_second <= 0:
        return {"label": "idle", "confident": False, "rate_per_day": None}

    time_to_empty_secs = current_balance / rate_per_second
    days_to_empty = time_to_empty_secs / 86400

    if days_to_empty < 1:
        label = "<1 day"
    elif days_to_empty <= 7:
        label = f"~{int(round(days_to_empty))} days"
    elif days_to_empty <= 30:
        label = ">7 days"
    else:
        label = ">30 days"

    return {"label": label, "confident": True, "rate_per_day": round(rate_per_day, 4)}


def _sim_health(balance: float | None, tiers: list) -> dict:
    """Return a health status dict for a SIM based on current balance vs tiers.

    tiers should be sorted descending (highest first).
    """
    if balance is None:
        return {"label": "No data", "level": "unknown", "icon": "?"}
    if not tiers:
        return {"label": "OK", "level": "ok", "icon": "✓"}
    tiers_sorted = sorted(tiers, reverse=True)
    if balance > tiers_sorted[0]:
        return {"label": "OK", "level": "ok", "icon": "✓"}
    if balance <= tiers_sorted[-1]:
        return {"label": "Critical", "level": "critical", "icon": "!"}
    return {"label": "Low", "level": "low", "icon": "↓"}


# Module-level app for `uvicorn app.main:app`.
app = create_app()
