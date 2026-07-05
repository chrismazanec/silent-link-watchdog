import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK", "1")
    monkeypatch.setenv("AUTH_DISABLED", "1")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    app = create_app(Settings())
    with TestClient(app) as c:
        yield c


def test_healthz_unauthenticated(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_metrics_unauthenticated(client):
    r = client.get("/metrics")
    assert r.status_code == 200
    assert "silentlink_" in r.text


def test_dashboard_open_when_auth_disabled(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Dashboard" in r.text


def test_dashboard_has_next_update_countdown(client):
    page = client.get("/")
    assert 'id="next-update"' in page.text
    assert "data-secs" in page.text or "idle" in page.text  # the countdown element is present


def test_add_and_list_sim(client):
    r = client.post("/sims", data={"name": "travel", "token": "secret-token"},
                    follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/sims")
    assert "travel" in page.text
    # The token must never be rendered back into the page.
    assert "secret-token" not in page.text


def test_settings_has_topic_generator(client):
    page = client.get("/settings")
    assert 'id="gen-topic"' in page.text
    assert "getRandomValues" in page.text          # client-side CSPRNG
    assert "Uint8Array(32)" in page.text            # 256 bits


def test_favicon_no_404(client):
    assert client.get("/favicon.ico").status_code == 204


def test_action_shows_toast(client):
    # Adding a SIM should surface a success toast on the redirected page.
    r = client.post("/sims", data={"name": "toasty", "token": "tok"},
                    follow_redirects=True)
    assert r.status_code == 200
    assert 'class="toast' in r.text
    assert "toasty" in r.text  # SIM name appears in the toast message
    # Toast is one-shot: the toast div is gone on a fresh GET.
    fresh = client.get("/sims").text
    assert 'class="toast' not in fresh


def test_failed_test_notify_shows_error_toast(client):
    # No ntfy topic configured in tests -> delivery fails -> error toast.
    r = client.post("/test-notify", follow_redirects=True)
    assert "toast-error" in r.text
    assert "failed" in r.text.lower()


def test_settings_roundtrip(client):
    r = client.post("/settings", data={
        "ntfy_topic": "my-secret-topic-123",
        "spike_drop": "0.75",
        "low_balance_tiers": "3, 1, 0.5",
        "daily_summary_time": "",
    }, follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/settings")
    assert "my-secret-topic-123" in page.text
    assert "0.75" in page.text
