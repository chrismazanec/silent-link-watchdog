"""Notification fan-out: ntfy push + webhook (generic / Slack / Discord) + Pushover.

Security: notification payloads NEVER contain the silent.link token or an
order-page link — that would leak the sole credential into every push payload
(and onto ntfy.sh's or the webhook receiver's servers). We send balance/usage
context only. This invariant applies to every backend and payload format here.

``send()`` delivers to every *configured* backend concurrently and reports
``sent=True`` if any of them succeeded — the alert engine retries on the next
poll only when all backends failed.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import httpx

from . import appconfig, metrics

# ntfy header priority names map straight to the X-Priority header values.
_VALID_PRIORITIES = {"min", "low", "default", "high", "max"}

# Pushover priority is an int in [-2, 2]; 2 ("emergency") additionally requires
# retry/expire params and repeats until acknowledged, which isn't configurable
# here, so "max" is capped at 1 ("high", bypasses quiet hours but doesn't repeat).
_PUSHOVER_PRIORITY = {"min": -2, "low": -1, "default": 0, "high": 1, "max": 1}


class NotifyResult:
    def __init__(self, sent: bool, detail: str = ""):
        self.sent = sent
        self.detail = detail


def webhook_format(url: str) -> str:
    """Payload format inferred from the webhook URL: slack | discord | generic."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "generic"
    host = (parts.hostname or "").lower()
    if host == "hooks.slack.com":
        return "slack"
    if host in {"discord.com", "discordapp.com"} and "/api/webhooks/" in parts.path:
        return "discord"
    return "generic"


async def _send_ntfy(title: str, body: str, priority: str, tags: list[str] | None) -> NotifyResult:
    server = (appconfig.get("ntfy_server") or "").rstrip("/")
    topic = (appconfig.get("ntfy_topic") or "").strip()
    token = (appconfig.get("ntfy_token") or "").strip()

    headers = {
        "Title": title,
        "Priority": priority,
    }
    if tags:
        headers["Tags"] = ",".join(tags)
    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = f"{server}/{topic}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, content=body.encode("utf-8"), headers=headers)
        if resp.status_code >= 400:
            return NotifyResult(False, f"HTTP {resp.status_code}")
        return NotifyResult(True)
    except httpx.HTTPError as e:
        return NotifyResult(False, f"network error: {e.__class__.__name__}")


async def _send_webhook(title: str, body: str, priority: str, tags: list[str] | None) -> NotifyResult:
    url = (appconfig.get("webhook_url") or "").strip()
    token = (appconfig.get("webhook_token") or "").strip()

    fmt = webhook_format(url)
    text = f"{title}\n{body}" if body else title
    headers: dict[str, str] = {}
    if fmt == "slack":
        payload = {"text": text}
    elif fmt == "discord":
        payload = {"content": text}
    else:
        payload = {"title": title, "body": body, "priority": priority, "tags": tags or []}
        # Slack/Discord embed the secret in the URL; only generic gets a header.
        if token:
            headers["Authorization"] = f"Bearer {token}"

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            return NotifyResult(False, f"HTTP {resp.status_code}")
        return NotifyResult(True)
    except httpx.HTTPError as e:
        return NotifyResult(False, f"network error: {e.__class__.__name__}")


async def _send_pushover(title: str, body: str, priority: str, tags: list[str] | None) -> NotifyResult:
    api_token = (appconfig.get("pushover_api_token") or "").strip()
    user_key = (appconfig.get("pushover_user_key") or "").strip()

    payload = {
        "token": api_token,
        "user": user_key,
        "title": title,
        "message": body or title,
        "priority": _PUSHOVER_PRIORITY.get(priority, 0),
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post("https://api.pushover.net/1/messages.json", data=payload)
        if resp.status_code >= 400:
            return NotifyResult(False, f"HTTP {resp.status_code}")
        return NotifyResult(True)
    except httpx.HTTPError as e:
        return NotifyResult(False, f"network error: {e.__class__.__name__}")


async def send(title: str, body: str, priority: str = "default", tags: list[str] | None = None) -> NotifyResult:
    if priority not in _VALID_PRIORITIES:
        priority = "default"

    backends = []
    if (appconfig.get("ntfy_server") or "").strip() and (appconfig.get("ntfy_topic") or "").strip():
        backends.append(("ntfy", _send_ntfy))
    if (appconfig.get("webhook_url") or "").strip():
        backends.append(("webhook", _send_webhook))
    if (appconfig.get("pushover_api_token") or "").strip() and (appconfig.get("pushover_user_key") or "").strip():
        backends.append(("pushover", _send_pushover))
    if not backends:
        return NotifyResult(False, "no notifier configured (set ntfy server/topic, a webhook URL, or Pushover keys)")

    results = await asyncio.gather(*(fn(title, body, priority, tags) for _, fn in backends))
    failures = []
    for (name, _), res in zip(backends, results):
        metrics.notifications_total.labels(
            backend=name, outcome="sent" if res.sent else "failed",
        ).inc()
        if not res.sent:
            failures.append(f"{name}: {res.detail}")
    return NotifyResult(any(r.sent for r in results), "; ".join(failures))
