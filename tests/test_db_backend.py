"""Tests for the dual-backend db layer.

Unit tests (no live DB needed)
-------------------------------
* ``_translate_sql_or_ignore`` — placeholder translation, datetime rewriting,
  INSERT OR IGNORE conversion.
* ``_needs_returning`` — id-table detection.
* ``_extract_insert_table`` — table name parsing.
* SQLite round-trip via the existing ``:memory:`` fixture.

Live PostgreSQL integration tests (gated behind ``TEST_DATABASE_URL``)
----------------------------------------------------------------------
These are skipped automatically when ``TEST_DATABASE_URL`` is not set in the
environment, so the default ``uv run pytest`` run remains fully offline.

To run them::

    TEST_DATABASE_URL=postgresql://user:pass@localhost/testdb uv run pytest \\
        tests/test_db_backend.py -v -k postgres

They exercise the real Postgres schema creation, INSERT/SELECT round-trips,
settings upsert, history_since datetime arithmetic, and the RETURNING id path.
"""

from __future__ import annotations

import os
import re

import pytest

from app import db as _db


# ---------------------------------------------------------------------------
# Helpers: import the private translation functions under test
# ---------------------------------------------------------------------------


_translate = _db._translate_sql_or_ignore
_needs_id = _db._needs_returning
_table = _db._extract_insert_table


# ---------------------------------------------------------------------------
# Unit tests: placeholder translation
# ---------------------------------------------------------------------------


class TestPlaceholderTranslation:
    def test_single_placeholder(self):
        out = _translate("SELECT * FROM sims WHERE id=?")
        assert "%s" in out
        assert "?" not in out

    def test_multiple_placeholders(self):
        out = _translate("INSERT INTO sims(name, token) VALUES(?, ?)")
        assert out.count("%s") == 2
        assert "?" not in out

    def test_no_placeholders_unchanged(self):
        sql = "SELECT * FROM sims ORDER BY id"
        out = _translate(sql)
        assert "?" not in out
        assert "%s" not in out

    def test_update_with_placeholders(self):
        out = _translate("UPDATE sims SET enabled=? WHERE id=?")
        assert out == "UPDATE sims SET enabled=%s WHERE id=%s"

    def test_delete_with_placeholder(self):
        out = _translate("DELETE FROM sims WHERE id=?")
        assert out == "DELETE FROM sims WHERE id=%s"


# ---------------------------------------------------------------------------
# Unit tests: datetime rewriting
# ---------------------------------------------------------------------------


class TestDatetimeTranslation:
    def test_datetime_now_no_arg(self):
        out = _translate("SELECT datetime('now')")
        assert "datetime" not in out
        # Must contain the Postgres equivalent
        assert "to_char" in out
        assert "YYYY-MM-DD HH24:MI:SS" in out
        assert "UTC" in out

    def test_datetime_now_with_arg(self):
        out = _translate("SELECT * FROM balance_history WHERE polled_at >= datetime('now', ?)")
        assert "to_char" in out
        assert "interval" in out
        assert "%s" in out
        # Should not contain the raw datetime('now', %s) literal
        assert "datetime(" not in out

    def test_datetime_now_in_update(self):
        sql = (
            "UPDATE topups SET status=?, updated_at=datetime('now'), "
            "settled_at=COALESCE(settled_at, datetime('now')) WHERE id=?"
        )
        out = _translate(sql)
        assert "datetime(" not in out
        assert out.count("to_char") == 2  # both occurrences replaced
        assert "%s" in out

    def test_datetime_now_only_update(self):
        sql = "UPDATE topups SET status=?, updated_at=datetime('now') WHERE id=?"
        out = _translate(sql)
        assert "datetime(" not in out
        assert "to_char" in out

    def test_no_datetime_no_change(self):
        sql = "SELECT id, name FROM sims WHERE enabled=%s"
        # Already translated — no datetime to change
        out = _translate(sql)
        assert "to_char" not in out


# ---------------------------------------------------------------------------
# Unit tests: INSERT OR IGNORE → ON CONFLICT DO NOTHING
# ---------------------------------------------------------------------------


class TestInsertOrIgnore:
    def test_insert_or_ignore_converted(self):
        sql = "INSERT OR IGNORE INTO alert_state(sim_id) VALUES(?)"
        out = _translate(sql)
        assert "OR IGNORE" not in out
        assert "ON CONFLICT DO NOTHING" in out
        assert "%s" in out

    def test_plain_insert_unchanged(self):
        sql = "INSERT INTO sims(name, token) VALUES(?, ?)"
        out = _translate(sql)
        assert "ON CONFLICT DO NOTHING" not in out
        assert "OR IGNORE" not in out

    def test_on_conflict_update_preserved(self):
        sql = (
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        out = _translate(sql)
        # Must NOT add a second ON CONFLICT clause
        assert out.count("ON CONFLICT") == 1
        assert "DO UPDATE SET value=excluded.value" in out


# ---------------------------------------------------------------------------
# Unit tests: _needs_returning / _extract_insert_table
# ---------------------------------------------------------------------------


class TestNeedsReturning:
    def test_insert_into_sims(self):
        assert _needs_id("INSERT INTO sims(name, token) VALUES(?, ?)") is True

    def test_insert_into_topups(self):
        assert _needs_id("INSERT INTO topups(sim_id, invoice_id) VALUES(?, ?)") is True

    def test_insert_into_events(self):
        assert _needs_id("INSERT INTO events(sim_id, kind, title, body, priority) VALUES(?, ?, ?, ?, ?)") is True

    def test_insert_into_balance_history(self):
        assert _needs_id("INSERT INTO balance_history(sim_id, balance_raw) VALUES(?, ?)") is True

    def test_insert_into_settings_no_returning(self):
        assert _needs_id("INSERT INTO settings(key, value) VALUES(?, ?)") is False

    def test_insert_or_ignore_into_alert_state_no_returning(self):
        assert _needs_id("INSERT OR IGNORE INTO alert_state(sim_id) VALUES(?)") is False

    def test_insert_into_alert_state_no_returning(self):
        assert _needs_id("INSERT INTO alert_state(sim_id) VALUES(?)") is False

    def test_update_no_returning(self):
        assert _needs_id("UPDATE sims SET enabled=? WHERE id=?") is False

    def test_delete_no_returning(self):
        assert _needs_id("DELETE FROM sims WHERE id=?") is False

    def test_select_no_returning(self):
        assert _needs_id("SELECT * FROM sims") is False


class TestExtractInsertTable:
    def test_simple_insert(self):
        assert _table("INSERT INTO sims(name) VALUES(?)") == "sims"

    def test_insert_or_ignore(self):
        assert _table("INSERT OR IGNORE INTO alert_state(sim_id) VALUES(?)") == "alert_state"

    def test_insert_or_replace(self):
        # INSERT OR REPLACE is not used in the codebase but the regex handles it
        assert _table("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)") == "settings"

    def test_update_returns_none(self):
        assert _table("UPDATE sims SET enabled=? WHERE id=?") is None

    def test_select_returns_none(self):
        assert _table("SELECT * FROM sims") is None


# ---------------------------------------------------------------------------
# SQLite round-trip via the in-memory fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def memdb_fresh():
    """Fresh in-memory SQLite db for each test (close first to reset globals)."""
    _db.close_db()
    _db.init_db(":memory:")
    yield
    _db.close_db()


class TestSQLiteRoundTrip:
    def test_execute_insert_returns_id(self, memdb_fresh):
        row_id = _db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", ("test", "tok"))
        assert isinstance(row_id, int)
        assert row_id > 0

    def test_query_one(self, memdb_fresh):
        _db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", ("alpha", "tok1"))
        row = _db.query_one("SELECT * FROM sims WHERE name=?", ("alpha",))
        assert row is not None
        assert row["name"] == "alpha"
        assert row["token"] == "tok1"
        assert row["enabled"] == 1

    def test_query_all(self, memdb_fresh):
        _db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", ("a", "t1"))
        _db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", ("b", "t2"))
        rows = _db.query("SELECT * FROM sims ORDER BY name")
        assert len(rows) == 2
        assert rows[0]["name"] == "a"
        assert rows[1]["name"] == "b"

    def test_settings_upsert(self, memdb_fresh):
        _db.set_setting("poll_interval_slow", 900)
        assert _db.get_setting("poll_interval_slow") == 900
        _db.set_setting("poll_interval_slow", 600)
        assert _db.get_setting("poll_interval_slow") == 600

    def test_insert_or_ignore_on_alert_state(self, memdb_fresh):
        sim_id = _db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", ("s", "t"))
        # First insert should succeed
        _db.execute("INSERT OR IGNORE INTO alert_state(sim_id) VALUES(?)", (sim_id,))
        # Second insert should be silently ignored (no duplicate key error)
        _db.execute("INSERT OR IGNORE INTO alert_state(sim_id) VALUES(?)", (sim_id,))
        rows = _db.query("SELECT * FROM alert_state WHERE sim_id=?", (sim_id,))
        assert len(rows) == 1

    def test_execute_update_returns_zero_or_ignored(self, memdb_fresh):
        sim_id = _db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", ("s", "t"))
        # UPDATE has no lastrowid — return value may be 0 or the previous rowid
        ret = _db.execute("UPDATE sims SET enabled=? WHERE id=?", (0, sim_id))
        # Callers don't use this; just confirm no exception
        assert isinstance(ret, int)

    def test_dict_conversion(self, memdb_fresh):
        """Rows from SQLite must support dict() — used in main.py:389."""
        _db.execute("INSERT INTO events(sim_id, kind, title, body, priority) VALUES(?, ?, ?, ?, ?)",
                    (None, "summary", "T", "B", "default"))
        row = _db.query_one("SELECT * FROM events")
        assert row is not None
        d = dict(row)
        assert "kind" in d
        assert d["kind"] == "summary"

    def test_created_at_text_format(self, memdb_fresh):
        """created_at defaults must be 'YYYY-MM-DD HH:MM:SS' (no Z, no T)."""
        _db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", ("x", "t"))
        row = _db.query_one("SELECT created_at FROM sims")
        ts = row["created_at"]
        # Must be exactly 19 chars: YYYY-MM-DD HH:MM:SS
        assert len(ts) == 19, f"unexpected timestamp format: {ts!r}"
        assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", ts), ts

    def test_all_settings(self, memdb_fresh):
        _db.set_setting("a", 1)
        _db.set_setting("b", [1, 2, 3])
        s = _db.all_settings()
        assert s["a"] == 1
        assert s["b"] == [1, 2, 3]


# ---------------------------------------------------------------------------
# Live PostgreSQL integration tests (skipped without TEST_DATABASE_URL)
# ---------------------------------------------------------------------------

_PG_URL = os.environ.get("TEST_DATABASE_URL", "")
_pg_reason = "TEST_DATABASE_URL not set — skipping live Postgres tests"


@pytest.fixture
def pg_db():
    """Stand up and tear down a fresh Postgres schema for each test.

    Connects directly using the test DATABASE_URL, drops and recreates all
    tables, then runs via the module-level db helpers so the full path is
    exercised (pool, translation, etc.).
    """
    import importlib
    # We need the module's backend to switch to postgres for this fixture.
    # Since _BACKEND is determined at import time from DATABASE_URL, we
    # set the env var first, then reload the db module.
    old_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = _PG_URL

    # Force-reload the module so _BACKEND and _DATABASE_URL are re-evaluated.
    import app.db as db_mod
    importlib.reload(db_mod)

    # Create schema (IF NOT EXISTS), then truncate every table so each test
    # gets a genuine clean slate with reset identity sequences.
    db_mod.init_db(":memory:")  # db_path ignored for Postgres
    with db_mod.cursor() as cur:
        cur.execute(
            "TRUNCATE sims, balance_history, alert_state, events, settings, topups "
            "RESTART IDENTITY CASCADE"
        )

    yield db_mod

    db_mod.close_db()
    if old_url is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = old_url

    # Restore the original module state.
    importlib.reload(db_mod)


@pytest.mark.skipif(not _PG_URL, reason=_pg_reason)
class TestPostgresRoundTrip:
    def test_insert_sim_returns_id(self, pg_db):
        row_id = pg_db.execute(
            "INSERT INTO sims(name, token) VALUES(?, ?)", ("pg-sim", "pg-tok")
        )
        assert isinstance(row_id, int)
        assert row_id > 0

    def test_query_sim_by_name(self, pg_db):
        pg_db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", ("pg-alpha", "tok"))
        row = pg_db.query_one("SELECT * FROM sims WHERE name=?", ("pg-alpha",))
        assert row is not None
        assert row["name"] == "pg-alpha"
        assert row["token"] == "tok"
        assert row["enabled"] == 1

    def test_settings_upsert(self, pg_db):
        pg_db.set_setting("poll_interval_slow", 900)
        assert pg_db.get_setting("poll_interval_slow") == 900
        pg_db.set_setting("poll_interval_slow", 300)
        assert pg_db.get_setting("poll_interval_slow") == 300

    def test_all_settings_returns_dict(self, pg_db):
        pg_db.set_setting("key_a", 42)
        pg_db.set_setting("key_b", [1, 2])
        s = pg_db.all_settings()
        assert s["key_a"] == 42
        assert s["key_b"] == [1, 2]

    def test_insert_or_ignore_alert_state(self, pg_db):
        sim_id = pg_db.execute(
            "INSERT INTO sims(name, token) VALUES(?, ?)", ("s", "t")
        )
        pg_db.execute("INSERT OR IGNORE INTO alert_state(sim_id) VALUES(?)", (sim_id,))
        pg_db.execute("INSERT OR IGNORE INTO alert_state(sim_id) VALUES(?)", (sim_id,))
        rows = pg_db.query("SELECT * FROM alert_state WHERE sim_id=?", (sim_id,))
        assert len(rows) == 1

    def test_event_insert_and_query(self, pg_db):
        sim_id = pg_db.execute(
            "INSERT INTO sims(name, token) VALUES(?, ?)", ("s2", "t2")
        )
        pg_db.execute(
            "INSERT INTO events(sim_id, kind, title, body, priority) VALUES(?, ?, ?, ?, ?)",
            (sim_id, "summary", "Title", "Body", "default"),
        )
        row = pg_db.query_one("SELECT * FROM events WHERE sim_id=?", (sim_id,))
        assert row is not None
        assert row["kind"] == "summary"
        # created_at must match YYYY-MM-DD HH:MM:SS format
        import re
        ts = row["created_at"]
        assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", ts), f"Bad ts: {ts!r}"

    def test_topup_insert_returns_id(self, pg_db):
        sim_id = pg_db.execute(
            "INSERT INTO sims(name, token) VALUES(?, ?)", ("s3", "t3")
        )
        topup_id = pg_db.execute(
            "INSERT INTO topups(sim_id, invoice_id, amount_usd, currency, status, checkout_link) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (sim_id, "INV-001", 5.0, "USD", "New", "https://example.com/i/INV-001"),
        )
        assert isinstance(topup_id, int)
        assert topup_id > 0
        row = pg_db.query_one("SELECT * FROM topups WHERE id=?", (topup_id,))
        assert row is not None
        assert row["invoice_id"] == "INV-001"
        assert row["amount_usd"] == 5.0

    def test_dict_row_supports_dict_conversion(self, pg_db):
        """Postgres dict_row must support dict(row) — used in main.py:389."""
        pg_db.execute(
            "INSERT INTO events(sim_id, kind, title, body, priority) VALUES(?, ?, ?, ?, ?)",
            (None, "test", "T", "B", "default"),
        )
        row = pg_db.query_one("SELECT * FROM events")
        assert row is not None
        d = dict(row)
        assert "kind" in d
        assert d["kind"] == "test"

    def test_history_since_datetime_arithmetic(self, pg_db):
        """datetime('now', '-900 seconds') translation must work in Postgres."""
        sim_id = pg_db.execute(
            "INSERT INTO sims(name, token) VALUES(?, ?)", ("s4", "t4")
        )
        # Insert a balance row with default polled_at (now).
        pg_db.execute(
            "INSERT INTO balance_history(sim_id, balance_raw) VALUES(?, ?)",
            (sim_id, 3.14),
        )
        # Query with time-based filter — should find the row just inserted.
        rows = pg_db.query(
            "SELECT * FROM balance_history WHERE sim_id=? "
            "AND polled_at >= datetime('now', ?) ORDER BY polled_at",
            (sim_id, "-10 seconds"),
        )
        assert len(rows) == 1
        assert abs(rows[0]["balance_raw"] - 3.14) < 0.001

    def test_update_topup_status_datetime_now(self, pg_db):
        """UPDATE with datetime('now') in SET clause must not error."""
        sim_id = pg_db.execute(
            "INSERT INTO sims(name, token) VALUES(?, ?)", ("s5", "t5")
        )
        topup_id = pg_db.execute(
            "INSERT INTO topups(sim_id, invoice_id, amount_usd, currency, status, checkout_link) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (sim_id, "INV-002", 10.0, "USD", "New", "https://example.com/i/INV-002"),
        )
        pg_db.execute(
            "UPDATE topups SET status=?, updated_at=datetime('now'), "
            "settled_at=COALESCE(settled_at, datetime('now')) WHERE id=?",
            ("Settled", topup_id),
        )
        row = pg_db.query_one("SELECT * FROM topups WHERE id=?", (topup_id,))
        assert row["status"] == "Settled"
        assert row["settled_at"] is not None
        import re
        assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", row["settled_at"])
