import pytest
from fastapi.testclient import TestClient

from app import auth
from app.config import Settings
from app.main import create_app


@pytest.fixture
def pw_client(tmp_path, monkeypatch):
    # Mock data, but auth stays ON: explicit AUTH_MODE beats the MOCK mapping.
    monkeypatch.setenv("MOCK", "1")
    monkeypatch.setenv("AUTH_MODE", "password")
    monkeypatch.setenv("AUTH_PASSWORD", "hunter2")
    monkeypatch.delenv("AUTH_DISABLED", raising=False)
    monkeypatch.delenv("AUTH_PASSWORD_HASH", raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    app = create_app(Settings())
    with TestClient(app) as c:
        yield c


def test_dashboard_redirects_to_login(pw_client):
    r = pw_client.get("/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/login"


def test_login_form_renders(pw_client):
    r = pw_client.get("/login")
    assert r.status_code == 200
    assert 'type="password"' in r.text


def test_wrong_password_rejected(pw_client):
    r = pw_client.post("/login", data={"password": "nope"})
    assert r.status_code == 401
    assert "Wrong password" in r.text


def test_correct_password_logs_in(pw_client):
    r = pw_client.post("/login", data={"password": "hunter2"}, follow_redirects=False)
    assert r.status_code == 303
    page = pw_client.get("/")
    assert page.status_code == 200
    assert "Dashboard" in page.text


def test_login_bounces_back_to_original_page(pw_client):
    pw_client.get("/settings", follow_redirects=False)        # stashes session["next"]
    r = pw_client.post("/login", data={"password": "hunter2"}, follow_redirects=False)
    assert r.headers["location"] == "/settings"


# --- mode resolution ----------------------------------------------------------

def test_auth_disabled_still_maps_to_none(monkeypatch):
    monkeypatch.delenv("AUTH_MODE", raising=False)
    monkeypatch.setenv("AUTH_DISABLED", "1")
    s = Settings()
    assert s.auth_mode == "none"
    assert not s.auth_enabled


def test_explicit_mode_beats_legacy_flags(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "password")
    monkeypatch.setenv("MOCK", "1")
    s = Settings()
    assert s.auth_mode == "password"
    assert s.auth_enabled


def test_invalid_mode_rejected(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "ldap")
    with pytest.raises(ValueError):
        Settings()


def test_none_mode_passthrough(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "none")
    monkeypatch.setenv("MOCK", "1")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    app = create_app(Settings())
    with TestClient(app) as c:
        assert c.get("/").status_code == 200
        # /login is a no-op redirect home in none mode.
        r = c.get("/login", follow_redirects=False)
        assert r.status_code == 303


# --- hashing ------------------------------------------------------------------

def test_hash_password_roundtrip():
    h = auth.hash_password("s3cret", iterations=1000)  # low iters: fast test
    assert h.startswith("pbkdf2-sha256$1000$")
    assert "s3cret" not in h
    s = Settings(auth_mode="password", auth_password="", auth_password_hash=h)
    assert auth.verify_password("s3cret", s)
    assert not auth.verify_password("wrong", s)


def test_hash_env_wins_over_plain_env():
    h = auth.hash_password("from-hash", iterations=1000)
    s = Settings(auth_mode="password", auth_password="from-plain", auth_password_hash=h)
    assert auth.verify_password("from-hash", s)
    assert not auth.verify_password("from-plain", s)


def test_garbage_hash_never_verifies():
    s = Settings(auth_mode="password", auth_password="", auth_password_hash="not$a$real$hash")
    assert not auth.verify_password("anything", s)
