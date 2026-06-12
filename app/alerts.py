"""Alert engine.

Pure-ish decision logic over a balance reading + stored state, with the actual
push delegated to an injected sender (defaults to ntfy). Covers:

* low-balance tier ladder (fire-once, re-arm on top-up with hysteresis)
* momentary-usage spike rule (drop over a rolling window, noise floor, cooldown)
* tiered failure handling (auth -> now; outage -> after a window; recovery msg)
* daily summary
* paid-by expiry warning

All timestamps are UTC. ``_now`` is module-level so tests can pin it.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from . import appconfig, metrics, models, notify
from .silentlink import BalanceInfo

Sender = Callable[..., Awaitable["notify.NotifyResult"]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: str | None) -> Optional[datetime]:
    if not value:
        return None
    s = value.strip().replace("Z", "+00:00")
    # SQLite datetime('now') yields 'YYYY-MM-DD HH:MM:SS' (space, no tz).
    if "T" not in s and " " in s:
        s = s.replace(" ", "T")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def usd(x: float) -> float:
    return round(x, 2)


def fmt(x: float) -> str:
    return f"${x:.2f}"


class AlertEngine:
    def __init__(self, sender: Sender | None = None):
        self._send = sender or notify.send

    async def _fire(self, sim_id: int | None, kind: str, title: str, body: str, priority: str,
                    tags: list[str] | None = None) -> bool:
        """Send a notification. Returns True only if delivery succeeded — callers
        must gate any 'already notified' state on this, so a failed send retries
        on the next poll instead of being silently dropped."""
        result = await self._send(title, body, priority=priority, tags=tags or [])
        # Log the event regardless so the dashboard reflects intent; note failures.
        logged_body = body if result.sent else f"{body}\n[delivery failed: {result.detail}]"
        models.log_event(sim_id, kind, title, logged_body, priority)
        if sim_id is not None:
            counter = metrics.alerts_total if result.sent else metrics.alert_deliveries_failed_total
            counter.labels(sim_id=str(sim_id), kind=kind).inc()
        return result.sent

    # --- balance evaluation (called on every successful poll) --------------

    async def evaluate_reading(self, sim: sqlite3.Row, info: BalanceInfo) -> None:
        sim_id = sim["id"]
        name = sim["name"]
        balance = info.balance_raw

        # A successful read means the SIM is reachable; clear any outage and
        # send a recovery note if we had previously alerted on an outage.
        await self._handle_recovery(sim)

        await self._check_low_balance(sim_id, name, balance)
        await self._check_spike(sim_id, name, balance)

    async def _check_low_balance(self, sim_id: int, name: str, balance: float) -> None:
        tiers = sorted((float(t) for t in appconfig.get("low_balance_tiers")), reverse=True)
        rearm_margin = float(appconfig.get("topup_rearm_delta"))
        fired = set(models.get_fired_tiers(sim_id))

        # Re-arm tiers the balance has clearly climbed back above (top-up).
        rearmed = {t for t in fired if balance > t + rearm_margin}
        if rearmed:
            fired -= rearmed

        newly = [t for t in tiers if balance <= t and t not in fired]
        if newly:
            worst = min(newly)  # most severe newly-crossed tier
            priority = appconfig.low_tier_priority(worst)
            sent = await self._fire(
                sim_id, "low_balance",
                f"{name}: balance below {fmt(worst)}",
                f"Balance is {fmt(balance)} (crossed {fmt(worst)}).",
                priority, tags=["warning"],
            )
            # Only mark tiers fired if delivered; otherwise retry next poll.
            if sent:
                fired |= set(newly)
        # Persist re-arming (and any newly-fired tiers) regardless.
        models.set_fired_tiers(sim_id, sorted(fired))

    async def _check_spike(self, sim_id: int, name: str, balance: float) -> None:
        window = int(appconfig.get("spike_window"))
        threshold = float(appconfig.get("spike_drop"))
        noise = float(appconfig.get("noise_floor"))
        cooldown = int(appconfig.get("spike_cooldown"))

        rows = models.history_since(sim_id, window)
        if len(rows) < 2:
            return
        peak = max(r["balance_raw"] for r in rows)
        drop = peak - balance
        if drop < threshold or drop <= noise:
            return

        state = models.get_alert_state(sim_id)
        last_spike = _parse_ts(state["last_spike_at"])
        now = _now()
        if last_spike and (now - last_spike).total_seconds() < cooldown:
            return

        minutes = max(1, window // 60)
        rate = drop / minutes
        sent = await self._fire(
            sim_id, "spike",
            f"{name}: usage spike",
            f"Dropped {fmt(drop)} in ~{minutes} min "
            f"(~{fmt(rate)}/min). Now {fmt(balance)}.",
            appconfig.PRIORITY["spike"], tags=["zap"],
        )
        # Start the cooldown only on successful delivery, so a failed send retries.
        if sent:
            models.update_alert_state(sim_id, last_spike_at=now.isoformat())

    # --- failure handling (called when a poll raises) ----------------------

    async def on_auth_failure(self, sim: sqlite3.Row, detail: str) -> None:
        sim_id = sim["id"]
        state = models.get_alert_state(sim_id)
        if not state["auth_notified"]:
            sent = await self._fire(
                sim_id, "failure",
                f"{sim['name']}: authentication failed",
                "The silent.link token was rejected. Check the token in settings.",
                appconfig.PRIORITY["auth_failure"], tags=["no_entry"],
            )
            if sent:
                models.update_alert_state(sim_id, auth_notified=1)

    async def on_outage(self, sim: sqlite3.Row, detail: str) -> None:
        """A transient (non-auth) failure. Notify only once the outage has
        persisted beyond the configured window."""
        sim_id = sim["id"]
        state = models.get_alert_state(sim_id)
        now = _now()
        fail_since = _parse_ts(state["fail_since"])
        if fail_since is None:
            fail_since = now
            models.update_alert_state(
                sim_id, fail_since=now.isoformat(),
                fail_count=(state["fail_count"] or 0) + 1,
            )
        else:
            models.update_alert_state(sim_id, fail_count=(state["fail_count"] or 0) + 1)

        window = int(appconfig.get("outage_window"))
        if not state["outage_notified"] and (now - fail_since).total_seconds() >= window:
            mins = int((now - fail_since).total_seconds() // 60)
            sent = await self._fire(
                sim_id, "failure",
                f"{sim['name']}: polling failing",
                f"Cannot reach silent.link for ~{mins} min ({detail}).",
                appconfig.PRIORITY["outage"], tags=["warning"],
            )
            if sent:
                models.update_alert_state(sim_id, outage_notified=1)

    async def _handle_recovery(self, sim: sqlite3.Row) -> None:
        sim_id = sim["id"]
        state = models.get_alert_state(sim_id)
        was_outage = state["outage_notified"]
        had_failures = state["fail_count"] or state["fail_since"] or state["auth_notified"]
        if not (was_outage or had_failures):
            return

        sent = True
        if was_outage:
            sent = await self._fire(
                sim_id, "recovery",
                f"{sim['name']}: polling recovered",
                "Balance polling is working again.",
                appconfig.PRIORITY["recovery"], tags=["white_check_mark"],
            )

        # Reset failure tracking. Clear the outage-notified flag only if the
        # recovery message was delivered, so an undelivered recovery retries.
        updates = {"fail_since": None, "fail_count": 0, "auth_notified": 0}
        if sent:
            updates["outage_notified"] = 0
        models.update_alert_state(sim_id, **updates)

    # --- expiry + daily summary --------------------------------------------

    async def check_expiry(self, sim: sqlite3.Row) -> None:
        paidby = _parse_ts(sim["paidby"])
        if paidby is None:
            return
        warn_days = int(appconfig.get("expiry_warn_days"))
        now = _now()
        days_left = (paidby - now).total_seconds() / 86400
        if days_left > warn_days:
            return
        state = models.get_alert_state(sim["id"])
        if state["paidby_notified"] == sim["paidby"]:
            return  # already warned for this paid-by date
        when = paidby.date().isoformat()
        sent = await self._fire(
            sim["id"], "expiry",
            f"{sim['name']}: service expiring",
            f"Service paid through {when} (~{int(days_left)} days). Top up to keep the number.",
            appconfig.PRIORITY["expiry"], tags=["calendar"],
        )
        if sent:
            models.update_alert_state(sim["id"], paidby_notified=sim["paidby"])

    async def maybe_daily_summary(self) -> None:
        hour = appconfig.get("daily_summary_hour")
        if hour is None:
            return
        now = _now()
        if now.hour != int(hour):
            return
        today = now.date().isoformat()
        sims = models.list_sims(include_disabled=False)
        if not sims:
            return
        # Use the first SIM's state row to hold the global last-summary date.
        anchor = sims[0]
        state = models.get_alert_state(anchor["id"])
        if state["last_summary"] == today:
            return

        lines = []
        for sim in sims:
            latest = models.latest_balance(sim["id"])
            if latest is None:
                lines.append(f"{sim['name']}: no data yet")
                continue
            bal = usd(latest["balance_raw"])
            day = models.history_since(sim["id"], 86400)
            burn = ""
            if len(day) >= 2:
                spent = max(0.0, day[0]["balance_raw"] - day[-1]["balance_raw"])
                burn = f", spent {fmt(spent)}/24h"
            lines.append(f"{sim['name']}: {fmt(bal)}{burn}")

        sent = await self._fire(
            None, "summary", "Daily balance summary", "\n".join(lines),
            appconfig.PRIORITY["summary"], tags=["bar_chart"],
        )
        # Mark today done only if delivered; otherwise retry on a later poll
        # within the summary hour.
        if sent:
            models.update_alert_state(anchor["id"], last_summary=today)
