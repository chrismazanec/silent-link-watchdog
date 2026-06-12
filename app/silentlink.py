"""Async client for the silent.link order + balance API.

Two-step flow (see silentlink-balance-api.md):
    POST /api/v1/order        -> imsi, plan, paidby, activated   (no balance)
    POST /api/v1/checkbalance -> BALANCE (raw float), MSISDN, ICCID, LASTUPDATE

The token is the sole credential. We never log it or full URLs. Honors the
documented 100 req / 15 min rate limit via the ratelimit-* response headers.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import httpx

BASE_URL = "https://silent.link"
HEADERS = {
    "Content-Type": "application/json",
    "X-Requested-With": "XMLHttpRequest",
}


class SilentLinkError(RuntimeError):
    """Generic API failure."""


class AuthError(SilentLinkError):
    """Token rejected — distinct so the alert engine can escalate immediately."""


class RateLimited(SilentLinkError):
    def __init__(self, reset_seconds: float | None):
        super().__init__("rate limited")
        self.reset_seconds = reset_seconds


@dataclass
class OrderInfo:
    imsi: str
    plan_name: str | None
    paidby: str | None
    activated: bool | None


@dataclass
class BalanceInfo:
    balance_raw: float
    iccid: str | None
    msisdn: str | None
    imsi: str | None
    last_update: str | None
    last_mcc: int | None
    last_mnc: int | None
    used: bool | None
    ratelimit_remaining: int | None = None
    ratelimit_reset: float | None = None


def token_fingerprint(token: str) -> str:
    """Short, non-reversible id for logs — never log the token itself."""
    return hashlib.sha256(token.encode()).hexdigest()[:8]


def _rl_remaining(resp: httpx.Response) -> int | None:
    v = resp.headers.get("ratelimit-remaining")
    return int(v) if v is not None and v.isdigit() else None


def _rl_reset(resp: httpx.Response) -> float | None:
    v = resp.headers.get("ratelimit-reset")
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None


class SilentLinkClient:
    def __init__(self, base_url: str = BASE_URL, timeout: float | None = None,
                 proxy: str | None = None):
        self.base_url = base_url.rstrip("/")
        if timeout is None:
            timeout = 30.0 if proxy else 15.0  # Tor round-trips are slow
        self._client = httpx.AsyncClient(
            base_url=self.base_url, headers=HEADERS, timeout=timeout,
            proxy=proxy or None,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "SilentLinkClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def _post(self, path: str, payload: dict) -> httpx.Response:
        try:
            resp = await self._client.post(path, json=payload)
        except httpx.HTTPError as e:
            raise SilentLinkError(f"network error: {e.__class__.__name__}") from e
        if resp.status_code == 429:
            raise RateLimited(_rl_reset(resp))
        if resp.status_code in (401, 403):
            raise AuthError(f"token rejected (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            raise SilentLinkError(f"HTTP {resp.status_code}")
        return resp

    async def get_order(self, token: str) -> OrderInfo:
        resp = await self._post("/api/v1/order", {"token": token})
        body = resp.json()
        if body.get("status") != "good":
            # An invalid token comes back as a non-good status, not a 401.
            raise AuthError(f"order status={body.get('status')!r}")
        data = body["data"]
        return OrderInfo(
            imsi=data["imsi"],
            plan_name=(data.get("plan") or {}).get("name"),
            paidby=data.get("paidby"),
            activated=data.get("activated"),
        )

    async def get_balance(self, token: str, imsi: str) -> BalanceInfo:
        resp = await self._post("/api/v1/checkbalance", {"imsi": imsi, "token": token})
        body = resp.json()
        if body.get("status") != "success":
            raise SilentLinkError(f"checkbalance status={body.get('status')!r}")
        data = body["data"]
        return BalanceInfo(
            balance_raw=float(data["BALANCE"]),
            iccid=data.get("ICCID"),
            msisdn=data.get("MSISDN"),
            imsi=data.get("IMSI"),
            last_update=data.get("LASTUPDATE"),
            last_mcc=data.get("LASTMCC"),
            last_mnc=data.get("LASTMNC"),
            used=data.get("USED"),
            ratelimit_remaining=_rl_remaining(resp),
            ratelimit_reset=_rl_reset(resp),
        )


class MockClient:
    """Deterministic offline client for --mock. Models a slowly draining SIM
    with a scripted usage spike, so the alert paths can be exercised locally."""

    def __init__(self, start_balance: float = 5.5, drain_per_call: float = 0.31):
        self._balance = start_balance
        self._drain = drain_per_call
        self._calls = 0

    async def aclose(self) -> None:  # parity with the real client
        return None

    async def __aenter__(self) -> "MockClient":
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def get_order(self, token: str) -> OrderInfo:
        return OrderInfo(
            imsi="260010000000000",
            plan_name="DATA.PLUS",
            paidby="2027-02-26T00:00:00.000Z",
            activated=True,
        )

    async def get_balance(self, token: str, imsi: str) -> BalanceInfo:
        self._calls += 1
        # Scripted spike on the 3rd call to exercise the spike rule.
        drop = self._drain * (5 if self._calls == 3 else 1)
        self._balance = max(0.0, self._balance - drop)
        # FX-reconversion noise around the true value.
        noisy = self._balance + ((self._calls % 3) - 1) * 0.013
        return BalanceInfo(
            balance_raw=round(noisy, 12),
            iccid="8948010010011671798",
            msisdn="48265252308",
            imsi=imsi,
            last_update="2026-06-11 00:27:12",
            last_mcc=230,
            last_mnc=2,
            used=self._calls > 1,
            ratelimit_remaining=99,
            ratelimit_reset=900.0,
        )


def make_client(settings) -> "SilentLinkClient | MockClient":
    """Build the client from bootstrap Settings (mock / base URL / SOCKS proxy)."""
    if settings.mock:
        return MockClient()
    return SilentLinkClient(
        base_url=settings.silentlink_base_url,
        proxy=settings.silentlink_proxy or None,
    )
