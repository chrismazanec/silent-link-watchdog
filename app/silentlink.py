"""Async client for the silent.link order + balance + top-up API.

Balance flow (see silentlink-balance-api.md):
    POST /api/v1/order        -> imsi, plan, paidby, activated   (no balance)
    POST /api/v1/checkbalance -> BALANCE (raw float), MSISDN, ICCID, LASTUPDATE

Top-up flow (the public /topup page is a thin client over these):
    POST /api/v1/topup        -> creates a BTCPay invoice (keyed on IMSI only)
    POST /api/v1/invoice      -> invoice status (New | Processing | Settled | ...)
    GET  /api/v1/fee          -> current on-chain network fee added to BTC invoices

Top-ups are keyed on the IMSI, NOT the token — no credential is involved, and the
returned checkout link (processor.silent.link/i/<id>) carries no token. The order/
balance token is the sole credential: we never log it or full URLs. Honors the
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
class TopupInvoice:
    invoice_id: str
    checkout_link: str
    status: str
    amount: str | None = None
    currency: str | None = None
    expires_at: float | None = None  # epoch seconds, when the invoice expires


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

    def _check(self, resp: httpx.Response) -> httpx.Response:
        if resp.status_code == 429:
            raise RateLimited(_rl_reset(resp))
        if resp.status_code in (401, 403):
            raise AuthError(f"token rejected (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            raise SilentLinkError(f"HTTP {resp.status_code}")
        return resp

    async def _post(self, path: str, payload: dict) -> httpx.Response:
        try:
            resp = await self._client.post(path, json=payload)
        except httpx.HTTPError as e:
            raise SilentLinkError(f"network error: {e.__class__.__name__}") from e
        return self._check(resp)

    async def _post_form(self, path: str, data: dict) -> httpx.Response:
        # The top-up/invoice endpoints are form-encoded, not JSON. Override the
        # client's default JSON Content-Type for this request.
        try:
            resp = await self._client.post(
                path, data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as e:
            raise SilentLinkError(f"network error: {e.__class__.__name__}") from e
        return self._check(resp)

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

    async def create_topup(self, imsi: str, amount_usd: float) -> TopupInvoice:
        """Create a BTCPay top-up invoice for a SIM, keyed on its IMSI.

        Mirrors the public /topup page's POST. No token is sent or required.
        The returned checkout link is where the user pays (BTC / Lightning /
        Monero) — the app never handles funds itself.
        """
        resp = await self._post_form(
            "/api/v1/topup",
            {"imsi": imsi, "amount": f"{amount_usd:g}", "currency": "USD"},
        )
        body = resp.json()
        if body.get("status") != "success":
            raise SilentLinkError(f"topup status={body.get('status')!r}")
        data = body["data"]
        link = data.get("checkoutLink") or data.get("url")
        if not data.get("id") or not link:
            raise SilentLinkError("topup response missing invoice id/link")
        exp = data.get("expirationTime")
        return TopupInvoice(
            invoice_id=data["id"],
            checkout_link=link,
            status=data.get("status") or "New",
            amount=str(data.get("amount")) if data.get("amount") is not None else None,
            currency=data.get("currency") or "USD",
            expires_at=float(exp) if isinstance(exp, (int, float)) else None,
        )

    async def invoice_status(self, invoice_id: str) -> str:
        """Current status of a top-up invoice: New | Processing | Settled | ..."""
        resp = await self._post_form("/api/v1/invoice", {"invoiceId": invoice_id})
        body = resp.json()
        status = body.get("status")
        if not status:
            raise SilentLinkError("invoice response missing status")
        return str(status)

    async def get_fee(self) -> dict:
        """On-chain network fee (USD) added to BTC invoices, plus the BTC/USD rate."""
        try:
            resp = await self._client.get("/api/v1/fee")
        except httpx.HTTPError as e:
            raise SilentLinkError(f"network error: {e.__class__.__name__}") from e
        return self._check(resp).json()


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

    async def create_topup(self, imsi: str, amount_usd: float) -> TopupInvoice:
        # Deterministic fake invoice; the checkout link points at a fake host so
        # nothing real is contacted in --mock.
        inv = f"mock-{imsi[-4:] or '0000'}-{int(amount_usd * 100):d}"
        return TopupInvoice(
            invoice_id=inv,
            checkout_link=f"https://processor.silent.link/i/{inv}",
            status="New",
            amount=f"{amount_usd:g}",
            currency="USD",
            expires_at=None,
        )

    async def invoice_status(self, invoice_id: str) -> str:
        # Mock invoices settle immediately so the happy path is exercisable.
        return "Settled"

    async def get_fee(self) -> dict:
        return {"fee": "0.18", "currencyRate": 63592, "feeRate": 2.0, "blockTarget": 6}


class SlowMockClient(MockClient):
    """Deterministic offline client that walks the on-chain invoice state machine.

    Each call to ``invoice_status`` advances the state one step along the
    canonical progression ``New → Processing → Settled``.  The progression is
    driven purely by a call counter — no wall-clock dependency — so tests are
    stable regardless of execution speed.

    Inherits everything from MockClient except ``invoice_status``, which is the
    only method under test here.
    """

    # State sequence that mirrors a real on-chain top-up:
    #   New       — invoice created, no payment detected yet
    #   Processing — 0-conf broadcast detected, awaiting block confirmation
    #   Settled   — fully confirmed; terminal paid state
    _STATUS_SEQUENCE = ["New", "Processing", "Settled"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._status_call = 0  # incremented each time invoice_status is called

    async def invoice_status(self, invoice_id: str) -> str:
        idx = min(self._status_call, len(self._STATUS_SEQUENCE) - 1)
        self._status_call += 1
        return self._STATUS_SEQUENCE[idx]


def make_client(settings) -> "SilentLinkClient | MockClient":
    """Build the client from bootstrap Settings (mock / base URL / SOCKS proxy)."""
    if settings.mock:
        return MockClient()
    return SilentLinkClient(
        base_url=settings.silentlink_base_url,
        proxy=settings.silentlink_proxy or None,
    )
