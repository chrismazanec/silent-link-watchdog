"""SQLite storage layer.

A single connection guarded by a re-entrant lock. The app is single-process and
low-traffic (one poll loop + a human clicking around), so a global serialized
connection is simpler and safe. Queries are sub-millisecond; we accept the brief
GIL hold rather than pulling in an async driver.

Holds three concerns: SIM definitions, balance history, and alert state — plus a
key/value settings table that backs the web-editable config.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

_conn: sqlite3.Connection | None = None
_lock = threading.RLock()


SCHEMA = """
CREATE TABLE IF NOT EXISTS sims (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    token       TEXT NOT NULL,
    imsi        TEXT,              -- cached from /order
    plan_name   TEXT,
    msisdn      TEXT,
    iccid       TEXT,
    paidby      TEXT,              -- ISO8601 service paid-through date
    activated   INTEGER,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS balance_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sim_id      INTEGER NOT NULL REFERENCES sims(id) ON DELETE CASCADE,
    balance_raw REAL NOT NULL,        -- high-precision float from the API
    last_update TEXT,                 -- LASTUPDATE from the carrier pull
    last_mcc    INTEGER,
    last_mnc    INTEGER,
    used        INTEGER,
    polled_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_balance_sim_time ON balance_history(sim_id, polled_at);

-- One row per SIM tracking alert bookkeeping (fired tiers, cooldowns, failures).
CREATE TABLE IF NOT EXISTS alert_state (
    sim_id          INTEGER PRIMARY KEY REFERENCES sims(id) ON DELETE CASCADE,
    fired_tiers     TEXT NOT NULL DEFAULT '[]',  -- JSON list of low-balance thresholds already alerted
    last_spike_at   TEXT,                          -- for spike cooldown
    fail_since      TEXT,                          -- first failure of current outage streak
    fail_count      INTEGER NOT NULL DEFAULT 0,
    outage_notified INTEGER NOT NULL DEFAULT 0,
    auth_notified   INTEGER NOT NULL DEFAULT 0,
    paidby_notified TEXT,                          -- the paidby value we already warned about
    last_summary    TEXT                           -- date (YYYY-MM-DD) of last daily summary
);

-- Append-only log of notifications actually sent, for the dashboard.
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sim_id      INTEGER REFERENCES sims(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,        -- low_balance | spike | failure | recovery | summary | expiry
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    priority    TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_events_time ON events(created_at);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL            -- JSON-encoded
);

-- Top-up invoices created via the in-app top-up flow. Tracks the BTCPay invoice
-- id + checkout link so we can poll its status; no token or funds are stored.
CREATE TABLE IF NOT EXISTS topups (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sim_id        INTEGER NOT NULL REFERENCES sims(id) ON DELETE CASCADE,
    invoice_id    TEXT NOT NULL UNIQUE,
    amount_usd    REAL NOT NULL,
    currency      TEXT NOT NULL DEFAULT 'USD',
    status        TEXT NOT NULL DEFAULT 'New',  -- BTCPay: New|Processing|Settled|Expired|Invalid
    checkout_link TEXT NOT NULL,                -- processor.silent.link/i/<id> (no token)
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    settled_at    TEXT
);
CREATE INDEX IF NOT EXISTS ix_topups_sim_time ON topups(sim_id, created_at);
"""


def init_db(db_path: str) -> None:
    global _conn
    with _lock:
        if _conn is not None:
            return
        if db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
        _conn = sqlite3.connect(db_path, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        _conn.executescript(SCHEMA)
        _conn.commit()


def close_db() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


@contextmanager
def cursor() -> Iterator[sqlite3.Cursor]:
    """Yield a cursor under the global lock, committing on success."""
    if _conn is None:
        raise RuntimeError("db not initialized; call init_db() first")
    with _lock:
        cur = _conn.cursor()
        try:
            yield cur
            _conn.commit()
        except Exception:
            _conn.rollback()
            raise
        finally:
            cur.close()


def query(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def query_one(sql: str, params: tuple = ()) -> sqlite3.Row | None:
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def execute(sql: str, params: tuple = ()) -> int:
    """Execute a write; return lastrowid."""
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.lastrowid


# --- settings key/value helpers -------------------------------------------

def get_setting(key: str, default: Any = None) -> Any:
    row = query_one("SELECT value FROM settings WHERE key=?", (key,))
    if row is None:
        return default
    return json.loads(row["value"])


def set_setting(key: str, value: Any) -> None:
    execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


def all_settings() -> dict[str, Any]:
    return {r["key"]: json.loads(r["value"]) for r in query("SELECT key, value FROM settings")}
