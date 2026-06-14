"""Data-access helpers over the SQLite layer."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import db


# --- SIMs ------------------------------------------------------------------

def add_sim(name: str, token: str) -> int:
    sim_id = db.execute("INSERT INTO sims(name, token) VALUES(?, ?)", (name, token))
    db.execute("INSERT OR IGNORE INTO alert_state(sim_id) VALUES(?)", (sim_id,))
    return sim_id


def list_sims(include_disabled: bool = True) -> list[sqlite3.Row]:
    if include_disabled:
        return db.query("SELECT * FROM sims ORDER BY id")
    return db.query("SELECT * FROM sims WHERE enabled=1 ORDER BY id")


def get_sim(sim_id: int) -> sqlite3.Row | None:
    return db.query_one("SELECT * FROM sims WHERE id=?", (sim_id,))


def set_sim_enabled(sim_id: int, enabled: bool) -> None:
    db.execute("UPDATE sims SET enabled=? WHERE id=?", (1 if enabled else 0, sim_id))


def delete_sim(sim_id: int) -> None:
    db.execute("DELETE FROM sims WHERE id=?", (sim_id,))


def update_sim_meta(sim_id: int, *, imsi: str | None = None, plan_name: str | None = None,
                    msisdn: str | None = None, iccid: str | None = None,
                    paidby: str | None = None, activated: bool | None = None) -> None:
    sets, params = [], []
    for col, val in (
        ("imsi", imsi), ("plan_name", plan_name), ("msisdn", msisdn),
        ("iccid", iccid), ("paidby", paidby),
    ):
        if val is not None:
            sets.append(f"{col}=?")
            params.append(val)
    if activated is not None:
        sets.append("activated=?")
        params.append(1 if activated else 0)
    if not sets:
        return
    params.append(sim_id)
    db.execute(f"UPDATE sims SET {', '.join(sets)} WHERE id=?", tuple(params))


# --- balance history -------------------------------------------------------

def record_balance(sim_id: int, *, balance_raw: float, last_update: str | None,
                   last_mcc: int | None, last_mnc: int | None, used: bool | None) -> None:
    db.execute(
        "INSERT INTO balance_history(sim_id, balance_raw, last_update, last_mcc, last_mnc, used) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (sim_id, balance_raw, last_update, last_mcc, last_mnc, 1 if used else 0),
    )


def latest_balance(sim_id: int) -> sqlite3.Row | None:
    return db.query_one(
        "SELECT * FROM balance_history WHERE sim_id=? ORDER BY polled_at DESC, id DESC LIMIT 1",
        (sim_id,),
    )


def history(sim_id: int, limit: int = 200) -> list[sqlite3.Row]:
    rows = db.query(
        "SELECT * FROM balance_history WHERE sim_id=? ORDER BY polled_at DESC, id DESC LIMIT ?",
        (sim_id, limit),
    )
    return list(reversed(rows))


def history_since(sim_id: int, seconds: int) -> list[sqlite3.Row]:
    return db.query(
        "SELECT * FROM balance_history WHERE sim_id=? "
        "AND polled_at >= datetime('now', ?) ORDER BY polled_at",
        (sim_id, f"-{int(seconds)} seconds"),
    )


# --- alert state -----------------------------------------------------------

def get_alert_state(sim_id: int) -> sqlite3.Row:
    row = db.query_one("SELECT * FROM alert_state WHERE sim_id=?", (sim_id,))
    if row is None:
        db.execute("INSERT INTO alert_state(sim_id) VALUES(?)", (sim_id,))
        row = db.query_one("SELECT * FROM alert_state WHERE sim_id=?", (sim_id,))
    return row


def update_alert_state(sim_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    params = list(fields.values()) + [sim_id]
    db.execute(f"UPDATE alert_state SET {cols} WHERE sim_id=?", tuple(params))


def get_fired_tiers(sim_id: int) -> list[float]:
    row = get_alert_state(sim_id)
    return json.loads(row["fired_tiers"])


def set_fired_tiers(sim_id: int, tiers: list[float]) -> None:
    update_alert_state(sim_id, fired_tiers=json.dumps(sorted(set(tiers))))


# --- events ----------------------------------------------------------------

def log_event(sim_id: int | None, kind: str, title: str, body: str, priority: str) -> None:
    db.execute(
        "INSERT INTO events(sim_id, kind, title, body, priority) VALUES(?, ?, ?, ?, ?)",
        (sim_id, kind, title, body, priority),
    )


def recent_events(limit: int = 50) -> list[sqlite3.Row]:
    return db.query(
        "SELECT e.*, s.name AS sim_name FROM events e "
        "LEFT JOIN sims s ON s.id = e.sim_id ORDER BY e.created_at DESC, e.id DESC LIMIT ?",
        (limit,),
    )


# --- top-ups ---------------------------------------------------------------

# Terminal paid statuses — blockchain confirmed (or Lightning settled).
# "Processing" means 0-conf detected but NOT yet confirmed; keep polling.
TOPUP_PAID = {"Settled", "Complete", "Confirmed"}
# Non-terminal in-flight status — payment detected, awaiting confirmation.
TOPUP_CONFIRMING = {"Processing"}
# Terminal failure statuses.
TOPUP_DEAD = {"Expired", "Invalid"}


def create_topup(sim_id: int, *, invoice_id: str, amount_usd: float, currency: str,
                 status: str, checkout_link: str) -> int:
    return db.execute(
        "INSERT INTO topups(sim_id, invoice_id, amount_usd, currency, status, checkout_link) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (sim_id, invoice_id, amount_usd, currency, status, checkout_link),
    )


def get_topup(topup_id: int) -> sqlite3.Row | None:
    return db.query_one(
        "SELECT t.*, s.name AS sim_name, s.imsi AS sim_imsi FROM topups t "
        "JOIN sims s ON s.id = t.sim_id WHERE t.id=?",
        (topup_id,),
    )


def get_topup_by_invoice(invoice_id: str) -> sqlite3.Row | None:
    return db.query_one("SELECT * FROM topups WHERE invoice_id=?", (invoice_id,))


def update_topup_status(topup_id: int, status: str, *, settled: bool = False) -> None:
    if settled:
        db.execute(
            "UPDATE topups SET status=?, updated_at=datetime('now'), "
            "settled_at=COALESCE(settled_at, datetime('now')) WHERE id=?",
            (status, topup_id),
        )
    else:
        db.execute(
            "UPDATE topups SET status=?, updated_at=datetime('now') WHERE id=?",
            (status, topup_id),
        )


def topups_for_sim(sim_id: int, limit: int = 10) -> list[sqlite3.Row]:
    return db.query(
        "SELECT * FROM topups WHERE sim_id=? ORDER BY created_at DESC, id DESC LIMIT ?",
        (sim_id, limit),
    )
