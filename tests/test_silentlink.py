import pytest

from app.config import Settings
from app.silentlink import MockClient, SilentLinkClient, make_client, token_fingerprint


def test_fingerprint_is_stable_and_not_the_token():
    fp = token_fingerprint("Fs7418WBrjF07iCFfuG6KsyqTtGt5W4xrgMvt0k46B")
    assert len(fp) == 8
    assert fp == token_fingerprint("Fs7418WBrjF07iCFfuG6KsyqTtGt5W4xrgMvt0k46B")
    assert "Fs7418" not in fp


def test_make_client_mock(monkeypatch):
    monkeypatch.setenv("MOCK", "1")
    assert isinstance(make_client(Settings()), MockClient)


async def test_make_client_passes_base_url_and_proxy(monkeypatch):
    monkeypatch.delenv("MOCK", raising=False)
    monkeypatch.setenv("AUTH_MODE", "none")
    monkeypatch.setenv("SILENTLINK_BASE_URL", "http://example.onion/")
    monkeypatch.setenv("SILENTLINK_PROXY", "socks5://127.0.0.1:9050")
    client = make_client(Settings())
    try:
        assert isinstance(client, SilentLinkClient)
        assert client.base_url == "http://example.onion"
        # Proxied connections default to the generous Tor timeout.
        assert client._client.timeout.connect == 30.0
    finally:
        await client.aclose()


async def test_direct_client_keeps_short_timeout():
    client = SilentLinkClient()
    try:
        assert client._client.timeout.connect == 15.0
    finally:
        await client.aclose()


async def test_mock_client_drains_and_spikes():
    c = MockClient(start_balance=5.5, drain_per_call=0.31)
    order = await c.get_order("tok")
    assert order.imsi
    balances = []
    for _ in range(5):
        info = await c.get_balance("tok", order.imsi)
        balances.append(info.balance_raw)
    # Third call is the scripted spike: a much larger single-step drop.
    drops = [balances[i - 1] - balances[i] for i in range(1, len(balances))]
    assert max(drops) == drops[1]  # index 1 == 3rd call
    assert balances[-1] < balances[0]
