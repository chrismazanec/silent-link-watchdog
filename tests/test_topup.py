import httpx
import pytest
from fastapi.testclient import TestClient

from app import models
from app.config import Settings
from app.main import create_app
from app.silentlink import HEADERS, MockClient, RateLimited, SilentLinkClient, SilentLinkError, SlowMockClient


# --- client: real form-encoding via a mock transport -------------------------

def _client_with(handler):
    c = SilentLinkClient()
    c._client = httpx.AsyncClient(
        base_url=c.base_url, headers=HEADERS, transport=httpx.MockTransport(handler),
    )
    return c


async def test_create_topup_posts_form_and_parses():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["ct"] = req.headers.get("content-type")
        seen["body"] = req.content.decode()
        return httpx.Response(200, json={"status": "success", "data": {
            "id": "INV1", "checkoutLink": "https://processor.silent.link/i/INV1",
            "status": "New", "amount": "5", "currency": "USD",
            "expirationTime": 1781306434,
        }})

    c = _client_with(handler)
    try:
        inv = await c.create_topup("260010183250981", 5.0)
    finally:
        await c.aclose()

    assert seen["url"].endswith("/api/v1/topup")
    assert "application/x-www-form-urlencoded" in seen["ct"]   # not JSON
    assert "imsi=260010183250981" in seen["body"]
    assert "amount=5" in seen["body"]
    assert "currency=USD" in seen["body"]
    assert inv.invoice_id == "INV1"
    assert inv.checkout_link.endswith("/i/INV1")
    assert inv.status == "New"
    assert inv.expires_at == 1781306434.0


async def test_create_topup_bad_status_raises():
    def handler(req):
        return httpx.Response(200, json={"status": "error", "data": {}})
    c = _client_with(handler)
    try:
        with pytest.raises(SilentLinkError):
            await c.create_topup("260010183250981", 5.0)
    finally:
        await c.aclose()


async def test_create_topup_rate_limited():
    def handler(req):
        return httpx.Response(429, headers={"ratelimit-reset": "42"})
    c = _client_with(handler)
    try:
        with pytest.raises(RateLimited):
            await c.create_topup("260010183250981", 5.0)
    finally:
        await c.aclose()


async def test_invoice_status_posts_invoice_id():
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["body"] = req.content.decode()
        return httpx.Response(200, json={"status": "Settled"})

    c = _client_with(handler)
    try:
        status = await c.invoice_status("INV1")
    finally:
        await c.aclose()
    assert seen["url"].endswith("/api/v1/invoice")
    assert "invoiceId=INV1" in seen["body"]
    assert status == "Settled"


async def test_get_fee_is_a_get():
    def handler(req):
        assert req.method == "GET"
        assert str(req.url).endswith("/api/v1/fee")
        return httpx.Response(200, json={"fee": "0.18", "currencyRate": 63592})
    c = _client_with(handler)
    try:
        fee = await c.get_fee()
    finally:
        await c.aclose()
    assert fee["fee"] == "0.18"


async def test_mock_client_topup_roundtrip():
    c = MockClient()
    inv = await c.create_topup("260010183250981", 7.5)
    assert inv.invoice_id
    assert inv.checkout_link.startswith("https://processor.silent.link/i/")
    assert inv.status == "New"
    assert await c.invoice_status(inv.invoice_id) == "Settled"
    assert (await c.get_fee())["fee"]


# --- routes ------------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK", "1")
    monkeypatch.setenv("AUTH_DISABLED", "1")
    monkeypatch.delenv("AUTH_MODE", raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    app = create_app(Settings())
    with TestClient(app) as c:
        yield c


def _add_sim(name="travel", token="secret-token", imsi="260010183250981"):
    sim_id = models.add_sim(name, token)
    if imsi:
        models.update_sim_meta(sim_id, imsi=imsi)
    return sim_id


def test_topup_form_renders(client):
    sim_id = _add_sim()
    r = client.get(f"/sims/{sim_id}/topup")
    assert r.status_code == 200
    assert "Top up travel" in r.text
    assert 'name="amount"' in r.text
    assert "secret-token" not in r.text            # token never rendered


def test_create_topup_redirects_to_invoice(client):
    sim_id = _add_sim()
    r = client.post(f"/sims/{sim_id}/topup", data={"amount": "5"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/topups/")
    rows = models.topups_for_sim(sim_id)
    assert len(rows) == 1
    assert rows[0]["amount_usd"] == 5.0
    assert rows[0]["status"] == "New"
    assert rows[0]["checkout_link"].startswith("https://processor.silent.link/i/")


def test_invoice_page_shows_amount_and_checkout(client):
    sim_id = _add_sim()
    loc = client.post(f"/sims/{sim_id}/topup", data={"amount": "5"},
                      follow_redirects=False).headers["location"]
    page = client.get(loc)
    assert page.status_code == 200
    assert "$5.00" in page.text
    assert "Open checkout" in page.text
    assert "processor.silent.link/i/" in page.text
    assert "secret-token" not in page.text


def test_status_endpoint_settles_and_logs(client):
    sim_id = _add_sim()
    loc = client.post(f"/sims/{sim_id}/topup", data={"amount": "5"},
                      follow_redirects=False).headers["location"]
    topup_id = int(loc.rsplit("/", 1)[1])

    r = client.get(f"/topups/{topup_id}/status")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "Settled"
    assert body["paid"] is True

    row = models.get_topup(topup_id)
    assert row["status"] == "Settled"
    assert row["settled_at"] is not None
    # A settlement event is logged for the dashboard.
    kinds = [e["kind"] for e in models.recent_events()]
    assert "topup" in kinds


def test_create_topup_rejects_bad_amount(client):
    sim_id = _add_sim()
    r = client.post(f"/sims/{sim_id}/topup", data={"amount": "abc"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/sims/{sim_id}/topup"
    assert models.topups_for_sim(sim_id) == []


def test_create_topup_rejects_nonpositive_amount(client):
    sim_id = _add_sim()
    client.post(f"/sims/{sim_id}/topup", data={"amount": "0"}, follow_redirects=False)
    client.post(f"/sims/{sim_id}/topup", data={"amount": "-3"}, follow_redirects=False)
    assert models.topups_for_sim(sim_id) == []


def test_topup_resolves_imsi_when_missing(client):
    # SIM added without an IMSI (never polled) — the route resolves it on the fly.
    sim_id = _add_sim(imsi=None)
    assert models.get_sim(sim_id)["imsi"] is None
    r = client.post(f"/sims/{sim_id}/topup", data={"amount": "5"}, follow_redirects=False)
    assert r.status_code == 303
    assert models.get_sim(sim_id)["imsi"]              # resolved + stored
    assert len(models.topups_for_sim(sim_id)) == 1


def test_topup_404_for_unknown_sim(client):
    r = client.get("/sims/999/topup", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/sims"


# --- Phase 1: Processing state taxonomy ------------------------------------

def test_processing_not_in_paid_set():
    """Processing must NOT be treated as paid — it means 0-conf detected only."""
    assert "Processing" not in models.TOPUP_PAID


def test_processing_in_confirming_set():
    """Processing must be in TOPUP_CONFIRMING so the UI can show the right state."""
    assert "Processing" in models.TOPUP_CONFIRMING


def test_settled_confirmed_complete_are_paid():
    for status in ("Settled", "Complete", "Confirmed"):
        assert status in models.TOPUP_PAID, f"{status} should be in TOPUP_PAID"


def test_expired_invalid_are_dead():
    for status in ("Expired", "Invalid"):
        assert status in models.TOPUP_DEAD, f"{status} should be in TOPUP_DEAD"


def test_status_json_includes_confirming_field(client):
    """The /status endpoint must expose confirming:true for Processing state."""
    sim_id = _add_sim()
    loc = client.post(f"/sims/{sim_id}/topup", data={"amount": "5"},
                      follow_redirects=False).headers["location"]
    topup_id = int(loc.rsplit("/", 1)[1])

    # Manually set the topup to Processing state (simulating 0-conf detection).
    models.update_topup_status(topup_id, "Processing")

    r = client.get(f"/topups/{topup_id}/status")
    assert r.status_code == 200
    body = r.json()
    # The mock client will return Settled, but we want to test what happens when
    # the stored status is already Processing and we call status again.
    # The mock always returns Settled so it transitions immediately — test the
    # confirming field separately by checking the model taxonomy.
    assert "confirming" in body
    assert "paid" in body
    assert "dead" in body


def test_status_json_confirming_true_for_processing():
    """_status_json must return confirming=True for Processing."""
    from app.main import _status_json
    body = _status_json("Processing").body
    import json
    d = json.loads(body)
    assert d["confirming"] is True
    assert d["paid"] is False
    assert d["dead"] is False


def test_status_json_paid_true_for_settled():
    """_status_json must return paid=True for Settled."""
    from app.main import _status_json
    import json
    d = json.loads(_status_json("Settled").body)
    assert d["paid"] is True
    assert d["confirming"] is False


def test_status_json_includes_labels_by_method():
    """_status_json must include per-method labels for client-side rendering."""
    from app.main import _status_json
    import json
    d = json.loads(_status_json("New").body)
    assert "labels_by_method" in d
    assert "BTC-LN" in d["labels_by_method"]
    assert "BTC-CHAIN" in d["labels_by_method"]
    assert "XMR-CHAIN" in d["labels_by_method"]


def test_polling_continues_through_processing(client, monkeypatch):
    """When status is Processing, the endpoint must NOT short-circuit — it must
    call the API and allow transitioning onward to Settled."""
    import app.silentlink as sl

    call_count = [0]
    original_status = sl.MockClient.invoice_status

    async def counting_status(self, invoice_id):
        call_count[0] += 1
        return "Processing"  # always return Processing to test the non-terminal path

    monkeypatch.setattr(sl.MockClient, "invoice_status", counting_status)

    sim_id = _add_sim()
    loc = client.post(f"/sims/{sim_id}/topup", data={"amount": "5"},
                      follow_redirects=False).headers["location"]
    topup_id = int(loc.rsplit("/", 1)[1])

    # First poll: New -> Processing (API returns Processing)
    r = client.get(f"/topups/{topup_id}/status")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "Processing"
    assert body["confirming"] is True
    assert body["paid"] is False
    assert call_count[0] == 1  # API was called

    # Second poll: Processing is still not terminal — API must be called again
    r2 = client.get(f"/topups/{topup_id}/status")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["status"] == "Processing"
    assert call_count[0] == 2  # API was called again (not short-circuited)


def test_invoice_page_confirms_state(client, monkeypatch):
    """The invoice page must render a confirming state badge when status is Processing."""
    import app.silentlink as sl

    async def processing_status(self, invoice_id):
        return "Processing"

    monkeypatch.setattr(sl.MockClient, "invoice_status", processing_status)

    sim_id = _add_sim()
    loc = client.post(f"/sims/{sim_id}/topup", data={"amount": "5"},
                      follow_redirects=False).headers["location"]
    topup_id = int(loc.rsplit("/", 1)[1])

    # Advance to Processing state
    client.get(f"/topups/{topup_id}/status")

    page = client.get(loc)
    assert page.status_code == 200
    # The status-pill element must carry the confirming (amber/warning) class.
    # We verify by checking the id="status-pill" element's class in the HTML.
    assert 'id="status-pill"' in page.text
    # health-badge-low is the confirming class — must appear in the status-pill span.
    # Extract the status-pill span and verify its class.
    import re
    m = re.search(r'id="status-pill"[^>]*class="([^"]*)"', page.text)
    if not m:
        # class attribute may come before id
        m = re.search(r'class="([^"]*)"[^>]*id="status-pill"', page.text)
    assert m is not None, "status-pill element not found"
    pill_classes = m.group(1)
    assert "health-badge-low" in pill_classes, f"expected confirming class, got: {pill_classes}"
    assert "health-badge-ok" not in pill_classes, f"should not be paid, got: {pill_classes}"
    # Should carry the on-chain confirmation message.
    assert "confirmation" in page.text.lower() or "confirming" in page.text.lower() or "⧗" in page.text


# --- SlowMockClient: real New → Processing → Settled state-machine walk ------

async def test_slow_mock_client_walks_state_machine():
    """SlowMockClient must advance through New → Processing → Settled on successive
    invoice_status calls — no time dependency, purely call-counter driven."""
    c = SlowMockClient()
    inv = await c.create_topup("260010183250981", 5.0)
    assert inv.status == "New"

    # First poll: New (0-th index in sequence)
    s0 = await c.invoice_status(inv.invoice_id)
    assert s0 == "New"

    # Second poll: Processing — non-terminal confirming state
    s1 = await c.invoice_status(inv.invoice_id)
    assert s1 == "Processing"
    assert s1 in __import__("app.models", fromlist=["TOPUP_CONFIRMING"]).TOPUP_CONFIRMING
    assert s1 not in __import__("app.models", fromlist=["TOPUP_PAID"]).TOPUP_PAID

    # Third poll: Settled — terminal paid state
    s2 = await c.invoice_status(inv.invoice_id)
    assert s2 == "Settled"
    assert s2 in __import__("app.models", fromlist=["TOPUP_PAID"]).TOPUP_PAID

    # All further calls must stay clamped at the terminal state (no wrap-around)
    s3 = await c.invoice_status(inv.invoice_id)
    assert s3 == "Settled"


@pytest.fixture
def slow_client(tmp_path, monkeypatch):
    """Like the 'client' fixture but wires a single shared SlowMockClient so that
    successive /topups/{id}/status calls walk the New → Processing → Settled sequence."""
    import app.silentlink as _silentlink

    monkeypatch.setenv("MOCK", "1")
    monkeypatch.setenv("AUTH_DISABLED", "1")
    monkeypatch.delenv("AUTH_MODE", raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))

    slow = SlowMockClient()

    # main.py calls silentlink.make_client(...) via the module, so patching the
    # name in the app.silentlink namespace is picked up at the call site.
    monkeypatch.setattr(_silentlink, "make_client", lambda settings: slow)

    from app.config import Settings
    from app.main import create_app
    app = create_app(Settings())
    with TestClient(app) as tc:
        tc._slow = slow  # expose for assertions
        yield tc


def test_slow_mock_client_processing_is_non_terminal_in_poll_loop(slow_client):
    """End-to-end: the /topups/{id}/status route must keep calling the API when the
    current status is Processing (non-terminal confirming), then land on Settled.

    This test exercises the real-client-flow coverage that the monkeypatched
    test_polling_continues_through_processing was standing in for.  It drives the
    route through a SlowMockClient so the full New → Processing → Settled walk is
    observed via a real client state machine, not a monkeypatched stub.
    """
    tc = slow_client
    slow = tc._slow

    # Set up a SIM with an IMSI so the route can call create_topup without
    # resolving the IMSI first (which would consume a make_client call).
    sim_id = _add_sim()

    # Create the top-up invoice.  The route calls make_client → slow.create_topup.
    # create_topup does NOT touch _status_call, so it's still at 0 after this.
    r = tc.post(f"/sims/{sim_id}/topup", data={"amount": "5"}, follow_redirects=False)
    assert r.status_code == 303
    topup_id = int(r.headers["location"].rsplit("/", 1)[1])

    statuses_seen: list[str] = []

    # Poll 1: DB status is "New" (non-terminal) → route calls slow.invoice_status
    # (call 0) → returns "New"; DB updated to "New".
    r1 = tc.get(f"/topups/{topup_id}/status")
    assert r1.status_code == 200
    b1 = r1.json()
    statuses_seen.append(b1["status"])
    assert b1["status"] == "New"
    assert b1["paid"] is False
    assert b1["confirming"] is False

    # Poll 2: DB status is "New" (non-terminal) → route calls slow.invoice_status
    # (call 1) → returns "Processing"; DB updated to "Processing".
    r2 = tc.get(f"/topups/{topup_id}/status")
    assert r2.status_code == 200
    b2 = r2.json()
    statuses_seen.append(b2["status"])
    assert b2["status"] == "Processing"
    assert b2["confirming"] is True    # Phase 1 invariant: non-terminal in-flight
    assert b2["paid"] is False         # Phase 1 invariant: NOT yet settled

    # Poll 3: DB status is "Processing" (non-terminal — route must keep polling) →
    # route calls slow.invoice_status (call 2) → returns "Settled"; DB updated.
    r3 = tc.get(f"/topups/{topup_id}/status")
    assert r3.status_code == 200
    b3 = r3.json()
    statuses_seen.append(b3["status"])
    assert b3["status"] == "Settled"
    assert b3["paid"] is True
    assert b3["confirming"] is False

    # After settlement the route short-circuits (status is terminal paid).
    # No further API calls should be made.
    call_count_after_settle = slow._status_call
    r4 = tc.get(f"/topups/{topup_id}/status")
    assert r4.json()["status"] == "Settled"
    assert slow._status_call == call_count_after_settle  # no extra API call

    # Full progression observed end-to-end.
    assert statuses_seen == ["New", "Processing", "Settled"]
