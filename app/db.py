"""Dual-backend storage layer: SQLite (default) or PostgreSQL.

Backend selection
-----------------
If the ``DATABASE_URL`` environment variable is set to a ``postgres://`` or
``postgresql://`` URL, the Postgres backend is activated.  Otherwise the app
falls back to the SQLite backend, which requires no extra dependencies and is
the zero-config default.

SQLite backend
--------------
A single global connection guarded by a re-entrant lock.  The app is
single-process and low-traffic (one poll loop + a human clicking around), so a
serialised connection is simpler and safe.  Queries are sub-millisecond; we
accept the brief GIL hold rather than pulling in an async driver.

PostgreSQL backend
------------------
Uses ``psycopg`` (v3) with a ``psycopg_pool.ConnectionPool`` (min 1 / max 10).
``psycopg`` is imported lazily inside the Postgres code path so the package is
not required when running on SQLite.  Install the ``postgres`` optional extra
to enable it::

    pip install "silent-link-watchdog[postgres]"
    # or: uv pip install "psycopg[binary]" psycopg_pool

All SQL placeholder characters (``?``) are translated to ``%s`` at the db
layer when Postgres is active, so callers across the application remain
unchanged.

Public API
----------
Both backends expose the same module-level functions:

* ``init_db(db_path)``  — initialize (``db_path`` ignored for Postgres)
* ``close_db()``        — shut down the connection / pool
* ``cursor()``          — context-manager yielding a raw cursor
* ``query(sql, params)``    — SELECT → list of rows
* ``query_one(sql, params)`` — SELECT → one row or None
* ``execute(sql, params)``   — write; returns ``lastrowid`` (or 0 when unused)
* ``get_setting / set_setting / all_settings`` — key/value config helpers

Row objects from both backends support by-name access (``row["col"]``) and can
be converted to plain dicts via ``dict(row)``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

log = logging.getLogger("silentlink.db")

# ---------------------------------------------------------------------------
# Backend detection
# ---------------------------------------------------------------------------

_DATABASE_URL: str | None = os.environ.get("DATABASE_URL") or None

# Normalise postgres:// → postgresql:// so psycopg accepts it.
if _DATABASE_URL and _DATABASE_URL.startswith("postgres://"):
    _DATABASE_URL = "postgresql://" + _DATABASE_URL[len("postgres://"):]

_BACKEND: str = "postgres" if _DATABASE_URL else "sqlite"

# ---------------------------------------------------------------------------
# SQL dialect helpers
# ---------------------------------------------------------------------------

# Tables that have an auto-generated integer `id` column.  Only INSERTs into
# these tables produce a meaningful return value (lastrowid / RETURNING id).
_ID_TABLES = frozenset({"sims", "balance_history", "events", "topups"})

_RE_INSERT_TABLE = re.compile(
    r"^\s*INSERT\s+(?:OR\s+\w+\s+)?INTO\s+(\w+)", re.IGNORECASE
)


def _translate_sql(sql: str) -> str:
    """Translate SQLite SQL to PostgreSQL dialect.

    Changes applied:
    * ``?`` placeholders → ``%s``
    * ``datetime('now')`` → Postgres equivalent that yields the same string
      format as SQLite (``YYYY-MM-DD HH24:MI:SS``, UTC, no timezone suffix)
    * ``datetime('now', ?)`` / ``datetime('now', %s)`` → Postgres interval
      arithmetic that produces the same UTC text format
    * ``INSERT OR IGNORE INTO`` → ``INSERT INTO … ON CONFLICT DO NOTHING``

    The translation is intentionally minimal: it only covers the SQL patterns
    actually present in the codebase.
    """
    # 1. Placeholders: ? → %s  (must come first, before any %s are introduced)
    sql = sql.replace("?", "%s")

    # 2. datetime('now', <interval>) — e.g. "datetime('now', ?)" which after
    #    step 1 becomes "datetime('now', %s)".  The interval is a SQLite string
    #    like "-900 seconds"; we convert to Postgres interval arithmetic.
    #    Result stays TEXT in the same YYYY-MM-DD HH24:MI:SS format.
    sql = re.sub(
        r"datetime\('now',\s*%s\)",
        r"to_char((now() AT TIME ZONE 'UTC') + (%s)::interval, 'YYYY-MM-DD HH24:MI:SS')",
        sql,
        flags=re.IGNORECASE,
    )

    # 3. datetime('now') without interval argument
    sql = re.sub(
        r"datetime\('now'\)",
        r"to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')",
        sql,
        flags=re.IGNORECASE,
    )

    # 4. INSERT OR IGNORE → INSERT … ON CONFLICT DO NOTHING
    sql = re.sub(
        r"\bINSERT\s+OR\s+IGNORE\b",
        "INSERT",
        sql,
        flags=re.IGNORECASE,
    )
    # Append ON CONFLICT DO NOTHING if we just had INSERT OR IGNORE.
    # We detect the pattern by checking whether the replacement was made;
    # simpler: always add it after the VALUES(...) block when the original
    # had OR IGNORE.  We handle this by tracking during step 4 separately.

    return sql


def _translate_sql_or_ignore(sql: str) -> str:
    """Full translation including INSERT OR IGNORE → ON CONFLICT DO NOTHING."""
    had_or_ignore = bool(re.search(r"\bINSERT\s+OR\s+IGNORE\b", sql, re.IGNORECASE))
    translated = _translate_sql(sql)
    if had_or_ignore:
        # Append ON CONFLICT DO NOTHING at the end (after the VALUES clause).
        translated = translated.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return translated


def _extract_insert_table(sql: str) -> str | None:
    """Return the table name from an INSERT statement, or None."""
    m = _RE_INSERT_TABLE.match(sql)
    return m.group(1).lower() if m else None


def _needs_returning(sql: str) -> bool:
    """True if this INSERT targets an id-bearing table."""
    table = _extract_insert_table(sql)
    return table in _ID_TABLES


# ---------------------------------------------------------------------------
# Postgres schema (separate from SQLite — type differences noted inline)
# ---------------------------------------------------------------------------

# SQLite datetime('now') produces 'YYYY-MM-DD HH:MM:SS' (UTC, no tz suffix).
# We replicate that format exactly in Postgres so all string comparisons,
# template rendering, and fromisoformat() calls work identically.
_PG_NOW = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')"

SCHEMA_PG = f"""
CREATE TABLE IF NOT EXISTS sims (
    id          BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    name        TEXT NOT NULL,
    token       TEXT NOT NULL,
    imsi        TEXT,
    plan_name   TEXT,
    msisdn      TEXT,
    iccid       TEXT,
    paidby      TEXT,
    activated   INTEGER,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT ({_PG_NOW})
);

CREATE TABLE IF NOT EXISTS balance_history (
    id          BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    sim_id      BIGINT NOT NULL REFERENCES sims(id) ON DELETE CASCADE,
    balance_raw DOUBLE PRECISION NOT NULL,
    last_update TEXT,
    last_mcc    INTEGER,
    last_mnc    INTEGER,
    used        INTEGER,
    polled_at   TEXT NOT NULL DEFAULT ({_PG_NOW})
);
CREATE INDEX IF NOT EXISTS ix_balance_sim_time ON balance_history(sim_id, polled_at);

CREATE TABLE IF NOT EXISTS alert_state (
    sim_id          BIGINT PRIMARY KEY REFERENCES sims(id) ON DELETE CASCADE,
    fired_tiers     TEXT NOT NULL DEFAULT '[]',
    last_spike_at   TEXT,
    fail_since      TEXT,
    fail_count      INTEGER NOT NULL DEFAULT 0,
    outage_notified INTEGER NOT NULL DEFAULT 0,
    auth_notified   INTEGER NOT NULL DEFAULT 0,
    paidby_notified TEXT,
    last_summary    TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id          BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    sim_id      BIGINT REFERENCES sims(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    priority    TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT ({_PG_NOW})
);
CREATE INDEX IF NOT EXISTS ix_events_time ON events(created_at);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS topups (
    id            BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    sim_id        BIGINT NOT NULL REFERENCES sims(id) ON DELETE CASCADE,
    invoice_id    TEXT NOT NULL UNIQUE,
    amount_usd    DOUBLE PRECISION NOT NULL,
    currency      TEXT NOT NULL DEFAULT 'USD',
    status        TEXT NOT NULL DEFAULT 'New',
    checkout_link TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT ({_PG_NOW}),
    updated_at    TEXT NOT NULL DEFAULT ({_PG_NOW}),
    settled_at    TEXT
);
CREATE INDEX IF NOT EXISTS ix_topups_sim_time ON topups(sim_id, created_at);
"""

# ---------------------------------------------------------------------------
# SQLite backend state
# ---------------------------------------------------------------------------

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

_conn: sqlite3.Connection | None = None
_lock = threading.RLock()

# ---------------------------------------------------------------------------
# Postgres backend state
# ---------------------------------------------------------------------------

_pg_pool: Any = None  # psycopg_pool.ConnectionPool, imported lazily
_pg_lock = threading.Lock()

# ---------------------------------------------------------------------------
# init / close
# ---------------------------------------------------------------------------


def init_db(db_path: str) -> None:
    """Initialise the storage backend.

    When ``DATABASE_URL`` is set, ``db_path`` is ignored and the Postgres
    backend is started instead.  Otherwise, SQLite is initialised at
    ``db_path`` exactly as before.
    """
    if _BACKEND == "postgres":
        _init_pg()
    else:
        _init_sqlite(db_path)


def close_db() -> None:
    """Shut down whichever backend is active."""
    if _BACKEND == "postgres":
        _close_pg()
    else:
        _close_sqlite()


# --- SQLite init/close ------------------------------------------------------


def _init_sqlite(db_path: str) -> None:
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


def _close_sqlite() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


# --- Postgres init/close ----------------------------------------------------


def _init_pg() -> None:
    global _pg_pool
    with _pg_lock:
        if _pg_pool is not None:
            return
        try:
            from psycopg_pool import ConnectionPool  # type: ignore[import]
            import psycopg  # type: ignore[import]
            from psycopg.rows import dict_row  # type: ignore[import]
        except ImportError as exc:
            raise ImportError(
                "DATABASE_URL is set but psycopg/psycopg_pool are not installed. "
                "Install the 'postgres' extra: pip install 'silent-link-watchdog[postgres]' "
                "or: pip install 'psycopg[binary]' psycopg_pool"
            ) from exc

        min_size = int(os.environ.get("PG_POOL_MIN", "1"))
        max_size = int(os.environ.get("PG_POOL_MAX", "10"))

        _pg_pool = ConnectionPool(
            _DATABASE_URL,
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row},
            open=True,
        )
        log.info("PostgreSQL pool opened (min=%d max=%d)", min_size, max_size)

        # Create schema DDL — run each statement individually (no executescript).
        with _pg_pool.connection() as conn:
            for stmt in _split_pg_schema(SCHEMA_PG):
                conn.execute(stmt)
            conn.commit()


def _close_pg() -> None:
    global _pg_pool
    with _pg_lock:
        if _pg_pool is not None:
            _pg_pool.close()
            _pg_pool = None
            log.info("PostgreSQL pool closed")


def _split_pg_schema(ddl: str) -> list[str]:
    """Split the schema DDL on semicolons, dropping empty chunks."""
    return [s.strip() for s in ddl.split(";") if s.strip()]


# ---------------------------------------------------------------------------
# cursor context-manager (backend-agnostic public API)
# ---------------------------------------------------------------------------


@contextmanager
def cursor():
    """Yield a cursor under the appropriate lock/pool, committing on success.

    For SQLite the cursor is a ``sqlite3.Cursor``.
    For Postgres it is a ``psycopg.Cursor`` with ``dict_row`` factory, so
    rows support by-name access (``row["col"]``) and ``dict(row)``.
    """
    if _BACKEND == "postgres":
        with _pg_cursor() as cur:
            yield cur
    else:
        with _sqlite_cursor() as cur:
            yield cur


@contextmanager
def _sqlite_cursor() -> Iterator[sqlite3.Cursor]:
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


@contextmanager
def _pg_cursor():
    if _pg_pool is None:
        raise RuntimeError("db not initialized; call init_db() first")
    with _pg_pool.connection() as conn:
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()


# ---------------------------------------------------------------------------
# Public query helpers
# ---------------------------------------------------------------------------


def query(sql: str, params: tuple = ()) -> list:
    """Execute a SELECT and return all rows."""
    if _BACKEND == "postgres":
        sql = _translate_sql_or_ignore(sql)
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def query_one(sql: str, params: tuple = ()):
    """Execute a SELECT and return the first row, or None."""
    if _BACKEND == "postgres":
        sql = _translate_sql_or_ignore(sql)
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def execute(sql: str, params: tuple = ()) -> int:
    """Execute a write statement; return lastrowid (or 0 when not applicable).

    For INSERT statements that target id-bearing tables (``sims``, ``topups``,
    ``events``, ``balance_history``), the generated id is captured and returned
    so callers that use it (e.g. ``add_sim``, ``create_topup``) keep working
    without change.

    For all other writes (UPDATE, DELETE, INSERT into ``settings`` /
    ``alert_state``) the return value is 0; all current callers that perform
    such writes already ignore the return value.
    """
    if _BACKEND == "postgres":
        return _pg_execute(sql, params)
    # SQLite path — unchanged behaviour.
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.lastrowid or 0


def _pg_execute(sql: str, params: tuple) -> int:
    """Postgres execute: translate SQL, optionally append RETURNING id."""
    wants_id = _needs_returning(sql)
    sql = _translate_sql_or_ignore(sql)
    if wants_id:
        sql = sql.rstrip().rstrip(";") + " RETURNING id"
    with cursor() as cur:
        cur.execute(sql, params)
        if wants_id:
            row = cur.fetchone()
            if row is not None:
                # dict_row gives us {"id": <value>}
                return int(row["id"])
    return 0


# ---------------------------------------------------------------------------
# Settings key/value helpers
# ---------------------------------------------------------------------------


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
