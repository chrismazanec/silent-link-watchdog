"""ntfy push notifier.

Security: notification bodies NEVER contain the silent.link token or an
order-page link — that would leak the sole credential into every push payload
(and onto ntfy.sh's servers). We send balance/usage context only.
"""

from __future__ import annotations

import httpx

from . import appconfig

# ntfy header priority names map straight to the X-Priority header values.
_VALID_PRIORITIES = {"min", "low", "default", "high", "max"}


class NotifyResult:
    def __init__(self, sent: bool, detail: str = ""):
        self.sent = sent
        self.detail = detail


async def send(title: str, body: str, priority: str = "default", tags: list[str] | None = None) -> NotifyResult:
    server = (appconfig.get("ntfy_server") or "").rstrip("/")
    topic = (appconfig.get("ntfy_topic") or "").strip()
    token = (appconfig.get("ntfy_token") or "").strip()

    if not server or not topic:
        return NotifyResult(False, "ntfy not configured (server/topic missing)")
    if priority not in _VALID_PRIORITIES:
        priority = "default"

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
            return NotifyResult(False, f"ntfy HTTP {resp.status_code}")
        return NotifyResult(True)
    except httpx.HTTPError as e:
        return NotifyResult(False, f"ntfy network error: {e.__class__.__name__}")
