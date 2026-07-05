"""Alert engine.

Pure-ish decision logic over a balance reading + stored state, with the actual
push delegated to an injected sender (defaults to ntfy). Covers:

* low-balance tier ladder (fire-once, re-arm on top-up with hysteresis)
* momentary-usage spike rule (drop over a rolling window, noise floor, cooldown)
* tiered failure handling (auth -> now; outage -> after a window; recovery msg)
* daily summary
* paid-by expiry warning

All timestamps are UTC. ``_now`` is module-level so tests can pin it.

Coalescing
----------
When a poller cycle polls many SIMs, the same alert *kind* can fire on multiple
SIMs in one pass (worst case: a global API outage fires one ``outage`` per SIM).
To avoid a burst of near-identical pushes, the poller creates a ``NotifyBuffer``
at the start of each tick, passes it to the engine, then calls
``await buf.flush(sender)`` once at the very end of the cycle.

The buffer accumulates pending entries per kind and collapses them:

* **single entry** → message is byte-identical to the un-buffered path (the
  single-SIM correctness invariant).
* **multiple entries** → one combined push per kind; wording and priority rules
  are described in ``NotifyBuffer.flush``.

Delivery contract (fire-once state)
------------------------------------
Per-SIM fire-once flags (``outage_notified``, fired tiers, etc.) must NOT be
committed until the corresponding push is confirmed delivered.  In the unbuffered
path ``_fire`` already enforces this: it sends first and returns the delivery
bool so callers guard their ``update_alert_state`` calls behind ``if sent:``.

In the buffered path the actual send is deferred to ``NotifyBuffer.flush``.
Callers therefore pass an ``on_delivered`` async callable to ``_fire``; the
buffer stores it alongside the pending alert and invokes it only after the
coalesced push for that kind succeeds.  If the flush fails the callback is
skipped, so the affected SIMs' state remains un-committed and the alert retries
on the next poll cycle — matching the unbuffered behaviour.

``log_event`` writes (the event-log row) are still written immediately inside
``_fire`` so per-SIM audit rows are always present regardless of delivery.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Awaitable, Callable, Optional

from . import appconfig, metrics, models, notify
from .silentlink import BalanceInfo

Sender = Callable[..., Awaitable["notify.NotifyResult"]]

# ntfy priority ordering (lower index = lower urgency).
_PRIORITY_ORDER = ["min", "low", "default", "high", "max"]


def _max_priority(a: str, b: str) -> str:
    """Return whichever of a, b is the higher ntfy priority."""
    order = _PRIORITY_ORDER
    ai = order.index(a) if a in order else 2  # default fallback
    bi = order.index(b) if b in order else 2
    return order[max(ai, bi)]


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


@dataclass
class _PendingAlert:
    """One buffered alert waiting to be coalesced and pushed."""
    sim_id: int | None
    kind: str
    title: str
    body: str
    priority: str
    tags: list[str]
    # Extra fields used when building combined messages.
    sim_name: str = ""
    # For low_balance: the tier that was crossed (used to pick combined wording).
    tier: float | None = None
    # For low_balance: the current balance (used in combined message detail).
    balance: float | None = None
    # Called (no args) after the coalesced push for this kind succeeds.
    # Left None when no per-SIM state needs to be committed on delivery.
    on_delivered: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)


class NotifyBuffer:
    """Collects alerts during one poll cycle and flushes them at the end.

    Usage::

        buf = NotifyBuffer()
        engine.set_buffer(buf)
        # ... poll all SIMs ...
        engine.set_buffer(None)
        await buf.flush(engine._send)

    ``flush`` sends at most one push per alert *kind*, collapsing N same-kind
    alerts into a single combined notification (priority = most severe member).
    """

    def __init__(self) -> None:
        # kind -> list of pending alerts (in arrival order)
        self._pending: dict[str, list[_PendingAlert]] = {}

    def add(self, alert: _PendingAlert) -> None:
        self._pending.setdefault(alert.kind, []).append(alert)

    async def flush(self, sender: Sender) -> None:
        """Emit one push per kind; coalesce multiple same-kind alerts.

        For each kind, the coalesced push is attempted once.  Per-SIM
        ``on_delivered`` callbacks are invoked only when the push succeeds; on
        failure they are skipped so the affected SIMs' fire-once state remains
        uncommitted and the alert retries on the next poll cycle.
        """
        for kind, alerts in self._pending.items():
            if not alerts:
                continue
            if len(alerts) == 1:
                # Single-alert path: message is byte-identical to the direct path.
                a = alerts[0]
                result = await sender(a.title, a.body, priority=a.priority, tags=a.tags)
            else:
                result = await self._flush_many(sender, kind, alerts)
            if result.sent:
                for a in alerts:
                    if a.on_delivered is not None:
                        await a.on_delivered()
        self._pending.clear()

    async def _flush_many(self, sender: Sender, kind: str, alerts: list[_PendingAlert]) -> "notify.NotifyResult":
        """Build and send a combined notification for N > 1 same-kind alerts."""
        n = len(alerts)
        # Priority = most severe member.
        priority = alerts[0].priority
        for a in alerts[1:]:
            priority = _max_priority(priority, a.priority)

        if kind == "outage":
            title = f"Cannot reach silent.link — {n} SIMs affected"
            body = "; ".join(a.sim_name for a in alerts)
            tags = ["warning"]
        elif kind == "recovery":
            title = f"{n} SIMs: polling recovered"
            body = "Balance polling is working again for: " + ", ".join(a.sim_name for a in alerts)
            tags = ["white_check_mark"]
        elif kind == "low_balance":
            # Most severe = lowest balance among the set.
            worst_alert = min(alerts, key=lambda a: a.balance if a.balance is not None else float("inf"))
            parts = [
                f"{a.sim_name} {fmt(a.balance)}" if a.balance is not None else a.sim_name
                for a in alerts
            ]
            title = f"{n} SIMs are low: {', '.join(parts)}"
            body = "Low balance on multiple SIMs: " + ", ".join(parts)
            tags = ["warning"]
        elif kind == "spike":
            title = f"{n} SIMs: usage spike"
            body = "\n".join(a.body for a in alerts)
            tags = ["zap"]
        elif kind == "expiry":
            title = f"{n} SIMs: service expiring"
            body = "\n".join(a.body for a in alerts)
            tags = ["calendar"]
        elif kind == "failure":
            title = f"{n} SIMs: polling failing"
            body = "\n".join(a.body for a in alerts)
            tags = ["warning"]
        else:
            # Unknown kind: fall back to first alert's title with a count note.
            a0 = alerts[0]
            title = a0.title
            body = "\n".join(a.body for a in alerts)
            tags = alerts[0].tags

        return await sender(title, body, priority=priority, tags=tags)


class AlertEngine:
    def __init__(self, sender: Sender | None = None):
        self._send = sender or notify.send
        self._buffer: NotifyBuffer | None = None

    def set_buffer(self, buf: NotifyBuffer | None) -> None:
        """Attach or detach the cycle-scoped coalescing buffer."""
        self._buffer = buf

    async def _fire(self, sim_id: int | None, kind: str, title: str, body: str, priority: str,
                    tags: list[str] | None = None, *,
                    _sim_name: str = "",
                    _tier: float | None = None,
                    _balance: float | None = None,
                    _on_delivered: Callable[[], Awaitable[None]] | None = None) -> bool:
        """Record the alert and either push immediately or buffer for coalescing.

        When a buffer is active (buffered path):
          - the event log row is written immediately (per-SIM, per the requirement)
          - the outbound push is deferred to ``NotifyBuffer.flush()``
          - ``_on_delivered`` (if provided) is stored in the pending alert and
            called by the buffer only after the coalesced push succeeds; on flush
            failure it is skipped so the caller's fire-once state stays uncommitted
          - returns False so the caller's ``if sent:`` guard does NOT commit state
            immediately (the deferred callback handles it instead)

        When no buffer is active (unbuffered path, original behaviour):
          - send, then log with success/failure annotation, update metrics
          - returns True only if delivery succeeded so callers can retry on failure
        """
        if self._buffer is not None:
            # Log the intent per-SIM now; defer only the outbound push.
            models.log_event(sim_id, kind, title, body, priority)
            if sim_id is not None:
                metrics.alerts_total.labels(sim_id=str(sim_id), kind=kind).inc()
            self._buffer.add(_PendingAlert(
                sim_id=sim_id,
                kind=kind,
                title=title,
                body=body,
                priority=priority,
                tags=list(tags or []),
                sim_name=_sim_name,
                tier=_tier,
                balance=_balance,
                on_delivered=_on_delivered,
            ))
            # Return False so callers' ``if sent:`` guards skip the immediate
            # state commit; the on_delivered callback handles it after flush.
            return False

        # Unbuffered path: send first, then log with delivery status (original behaviour).
        result = await self._send(title, body, priority=priority, tags=tags or [])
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

            # Capture the newly-crossed tiers in a closure so the callback can
            # commit them after confirmed delivery (buffered path).  In the
            # unbuffered path ``sent`` is the actual delivery bool and we apply
            # the update inline as before.
            newly_set = set(newly)

            async def _commit_low_balance() -> None:
                current = set(models.get_fired_tiers(sim_id))
                models.set_fired_tiers(sim_id, sorted(current | newly_set))

            sent = await self._fire(
                sim_id, "low_balance",
                f"{name}: balance below {fmt(worst)}",
                f"Balance is {fmt(balance)} (crossed {fmt(worst)}).",
                priority, tags=["warning"],
                _sim_name=name, _tier=worst, _balance=balance,
                _on_delivered=_commit_low_balance,
            )
            # Only mark tiers fired if delivered (unbuffered path); otherwise
            # retry next poll.  In the buffered path sent=False always, so this
            # branch is never taken — the callback handles it instead.
            if sent:
                fired |= newly_set
        # Persist re-arming (and any newly-fired tiers from the unbuffered path)
        # regardless.  In the buffered path this only writes the re-armed state;
        # newly-crossed tiers are written by _commit_low_balance after flush.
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
        spike_ts = now.isoformat()

        async def _commit_spike() -> None:
            models.update_alert_state(sim_id, last_spike_at=spike_ts)

        sent = await self._fire(
            sim_id, "spike",
            f"{name}: usage spike",
            f"Dropped {fmt(drop)} in ~{minutes} min "
            f"(~{fmt(rate)}/min). Now {fmt(balance)}.",
            appconfig.PRIORITY["spike"], tags=["zap"],
            _sim_name=name,
            _on_delivered=_commit_spike,
        )
        # Start the cooldown only on successful delivery, so a failed send retries.
        # In the buffered path sent=False always; the callback handles it instead.
        if sent:
            models.update_alert_state(sim_id, last_spike_at=spike_ts)

    # --- failure handling (called when a poll raises) ----------------------

    async def on_auth_failure(self, sim: sqlite3.Row, detail: str) -> None:
        sim_id = sim["id"]
        state = models.get_alert_state(sim_id)
        if not state["auth_notified"]:
            async def _commit_auth() -> None:
                models.update_alert_state(sim_id, auth_notified=1)

            sent = await self._fire(
                sim_id, "failure",
                f"{sim['name']}: authentication failed",
                "The silent.link token was rejected. Check the token in settings.",
                appconfig.PRIORITY["auth_failure"], tags=["no_entry"],
                _on_delivered=_commit_auth,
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

            async def _commit_outage() -> None:
                models.update_alert_state(sim_id, outage_notified=1)

            sent = await self._fire(
                sim_id, "outage",
                f"{sim['name']}: polling failing",
                f"Cannot reach silent.link for ~{mins} min ({detail}).",
                appconfig.PRIORITY["outage"], tags=["warning"],
                _sim_name=sim["name"],
                _on_delivered=_commit_outage,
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
            async def _commit_recovery() -> None:
                models.update_alert_state(
                    sim_id, fail_since=None, fail_count=0,
                    auth_notified=0, outage_notified=0,
                )

            sent = await self._fire(
                sim_id, "recovery",
                f"{sim['name']}: polling recovered",
                "Balance polling is working again.",
                appconfig.PRIORITY["recovery"], tags=["white_check_mark"],
                _sim_name=sim["name"],
                _on_delivered=_commit_recovery,
            )

        # Reset failure tracking. Clear the outage-notified flag only if the
        # recovery message was delivered, so an undelivered recovery retries.
        # In the buffered path sent=False always; the callback handles the full
        # reset.  In the unbuffered path (or when there was no outage to announce)
        # we apply the update inline as before.
        if not was_outage:
            # No outage was announced, so no recovery push needed; just clear
            # the failure counters unconditionally (same as before).
            models.update_alert_state(
                sim_id, fail_since=None, fail_count=0, auth_notified=0,
            )
        elif sent:
            # Unbuffered path delivered successfully: clear everything.
            models.update_alert_state(
                sim_id, fail_since=None, fail_count=0,
                auth_notified=0, outage_notified=0,
            )
        else:
            # Unbuffered delivery failed OR buffered (sent=False): clear failure
            # counters but leave outage_notified so the recovery retries.
            models.update_alert_state(
                sim_id, fail_since=None, fail_count=0, auth_notified=0,
            )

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
        sim_id = sim["id"]
        paidby_val = sim["paidby"]

        async def _commit_expiry() -> None:
            models.update_alert_state(sim_id, paidby_notified=paidby_val)

        sent = await self._fire(
            sim_id, "expiry",
            f"{sim['name']}: service expiring",
            f"Service paid through {when} (~{int(days_left)} days). Top up to keep the number.",
            appconfig.PRIORITY["expiry"], tags=["calendar"],
            _sim_name=sim["name"],
            _on_delivered=_commit_expiry,
        )
        if sent:
            models.update_alert_state(sim_id, paidby_notified=paidby_val)

    async def maybe_daily_summary(self) -> None:
        raw = appconfig.get("daily_summary_time")
        if raw in (None, ""):
            return
        s = str(raw)
        try:
            if ":" in s:
                hh, mm = (int(x) for x in s.split(":", 1))
            else:  # tolerate legacy bare-hour values
                hh, mm = int(s), 0
        except (ValueError, TypeError):
            return
        try:
            tz = ZoneInfo(appconfig.get("daily_summary_tz") or "UTC")
        except Exception:  # unknown / missing zone data → fall back to UTC
            tz = timezone.utc
        # Evaluate against the user's local wall clock, not UTC.
        now = _now().astimezone(tz)
        # Fire on the first poll at or after the target time; the last_summary
        # date guard below keeps it to once per day even if polls are sparse.
        if now.hour * 60 + now.minute < hh * 60 + mm:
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

        anchor_id = anchor["id"]

        async def _commit_summary() -> None:
            models.update_alert_state(anchor_id, last_summary=today)

        sent = await self._fire(
            None, "summary", "Daily balance summary", "\n".join(lines),
            appconfig.PRIORITY["summary"], tags=["bar_chart"],
            _on_delivered=_commit_summary,
        )
        # Mark today done only if delivered; otherwise retry on a later poll
        # within the summary hour.  In the buffered path sent=False always;
        # the callback handles it instead.
        if sent:
            models.update_alert_state(anchor_id, last_summary=today)
