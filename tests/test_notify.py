import httpx
import pytest

from app import appconfig, notify


class _Recorder:
    """Stands in for httpx.AsyncClient inside notify; captures every POST."""

    def __init__(self):
        self.calls = []
        self.fail_hosts: set[str] = set()

    async def post(self, url, content=None, json=None, headers=None):
        self.calls.append({
            "url": str(url), "content": content, "json": json,
            "headers": dict(headers or {}),
        })
        status = 500 if httpx.URL(str(url)).host in self.fail_hosts else 200
        return httpx.Response(status, request=httpx.Request("POST", str(url)))


@pytest.fixture
def record(monkeypatch, memdb):
    rec = _Recorder()

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return rec

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr(notify.httpx, "AsyncClient", FakeClient)
    return rec


def test_webhook_format_detection():
    assert notify.webhook_format("https://hooks.slack.com/services/T0/B0/xyz") == "slack"
    assert notify.webhook_format("https://discord.com/api/webhooks/123/tok") == "discord"
    assert notify.webhook_format("https://discordapp.com/api/webhooks/123/tok") == "discord"
    assert notify.webhook_format("https://discord.com/other/path") == "generic"
    assert notify.webhook_format("https://example.com/hook") == "generic"
    assert notify.webhook_format("not a url") == "generic"


async def test_nothing_configured(record):
    result = await notify.send("t", "b")
    assert not result.sent
    assert "no notifier configured" in result.detail
    assert record.calls == []


async def test_generic_webhook_payload_and_token(record):
    appconfig.set("webhook_url", "https://example.com/hook")
    appconfig.set("webhook_token", "whsec")
    result = await notify.send("Low balance", "SIM travel at $0.50", priority="high", tags=["warning"])
    assert result.sent
    [call] = record.calls
    assert call["json"] == {
        "title": "Low balance", "body": "SIM travel at $0.50",
        "priority": "high", "tags": ["warning"],
    }
    assert call["headers"]["Authorization"] == "Bearer whsec"


async def test_slack_payload_no_auth_header(record):
    appconfig.set("webhook_url", "https://hooks.slack.com/services/T0/B0/xyz")
    appconfig.set("webhook_token", "should-not-be-sent")
    result = await notify.send("Title", "Body")
    assert result.sent
    [call] = record.calls
    assert call["json"] == {"text": "Title\nBody"}
    assert "Authorization" not in call["headers"]


async def test_discord_payload(record):
    appconfig.set("webhook_url", "https://discord.com/api/webhooks/123/tok")
    result = await notify.send("Title", "Body")
    assert record.calls[0]["json"] == {"content": "Title\nBody"}


async def test_fanout_one_fails_one_succeeds(record):
    appconfig.set("ntfy_server", "https://ntfy.example")
    appconfig.set("ntfy_topic", "topic-1")
    appconfig.set("webhook_url", "https://example.com/hook")
    record.fail_hosts = {"ntfy.example"}
    result = await notify.send("t", "b")
    assert result.sent                       # any backend succeeding counts
    assert "ntfy" in result.detail           # but the failure is reported
    assert len(record.calls) == 2


async def test_fanout_all_fail(record):
    appconfig.set("ntfy_server", "https://ntfy.example")
    appconfig.set("ntfy_topic", "topic-1")
    record.fail_hosts = {"ntfy.example"}
    result = await notify.send("t", "b")
    assert not result.sent
    assert "HTTP 500" in result.detail


async def test_payloads_never_contain_token_material(record):
    # The security invariant: callers pass balance context only, and notify
    # must not add anything from settings beyond auth headers.
    appconfig.set("webhook_url", "https://example.com/hook")
    await notify.send("silent.link watchdog: low balance", "travel at $0.50", tags=["warning"])
    import json as _json
    raw = _json.dumps(record.calls[0]["json"])
    assert "token" not in raw.lower()
