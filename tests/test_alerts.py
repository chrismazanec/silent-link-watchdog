from datetime import datetime, timedelta, timezone

import pytest

from app import alerts, appconfig, models
from app.alerts import AlertEngine, NotifyBuffer
from app.notify import NotifyResult
from app.silentlink import BalanceInfo


class FakeSender:
    def __init__(self):
        self.calls = []

    async def __call__(self, title, body, priority="default", tags=None):
        self.calls.append({"title": title, "body": body, "priority": priority})
        return NotifyResult(True)

    def kinds_titles(self):
        return [c["title"] for c in self.calls]


class FailingSender:
    """Simulates ntfy delivery failures (e.g. HTTP 429), then optionally recovers
    after ``fail_first`` attempts."""

    def __init__(self, fail_first=999):
        self.calls = 0
        self.fail_first = fail_first

    async def __call__(self, title, body, priority="default", tags=None):
        self.calls += 1
        return NotifyResult(self.calls > self.fail_first, "ntfy HTTP 429")


def _info(balance, **kw):
    return BalanceInfo(
        balance_raw=balance, iccid="I", msisdn="M", imsi="X",
        last_update="2026-06-11 00:00:00", last_mcc=230, last_mnc=2, used=True, **kw
    )


def _add_sim():
    sid = models.add_sim("test", "tok-secret")
    return models.get_sim(sid)


async def test_low_balance_fires_once_then_rearms(memdb):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim = _add_sim()

    # Drop to $2.50 -> crosses $3 only.
    await eng.evaluate_reading(sim, _info(2.50))
    assert sender.calls[-1]["title"] == "test: balance below $3.00"
    assert models.get_fired_tiers(sim["id"]) == [3.0]

    # Still $2.40, no new tier crossed -> no new alert.
    before = len(sender.calls)
    await eng.evaluate_reading(sim, _info(2.40))
    assert len(sender.calls) == before

    # Drop to $0.40 -> crosses 2,1,0.5; alert names the most severe ($0.50).
    await eng.evaluate_reading(sim, _info(0.40))
    assert sender.calls[-1]["title"] == "test: balance below $0.50"
    assert sender.calls[-1]["priority"] == "high"
    assert set(models.get_fired_tiers(sim["id"])) == {3.0, 2.0, 1.0, 0.5}

    # Top-up back to $5 re-arms everything; a later dip re-alerts.
    await eng.evaluate_reading(sim, _info(5.0))
    assert models.get_fired_tiers(sim["id"]) == []
    await eng.evaluate_reading(sim, _info(2.5))
    assert sender.calls[-1]["title"] == "test: balance below $3.00"


async def test_low_balance_retries_on_delivery_failure(memdb):
    # Delivery fails the first time, succeeds the second.
    sender = FailingSender(fail_first=1)
    eng = AlertEngine(sender)
    sim = _add_sim()

    await eng.evaluate_reading(sim, _info(2.50))  # send fails -> tier NOT marked
    assert models.get_fired_tiers(sim["id"]) == []

    await eng.evaluate_reading(sim, _info(2.50))  # retry -> delivered -> marked
    assert models.get_fired_tiers(sim["id"]) == [3.0]
    assert sender.calls == 2


async def test_spike_cooldown_not_started_on_failed_delivery(memdb):
    sender = FailingSender(fail_first=1)
    eng = AlertEngine(sender)
    sim = _add_sim()
    for b in (5.0, 4.0):
        models.record_balance(sim["id"], balance_raw=b, last_update=None,
                              last_mcc=None, last_mnc=None, used=True)

    await eng._check_spike(sim["id"], sim["name"], 4.0)  # fails
    assert models.get_alert_state(sim["id"])["last_spike_at"] is None  # no cooldown set
    await eng._check_spike(sim["id"], sim["name"], 4.0)  # retry succeeds
    assert models.get_alert_state(sim["id"])["last_spike_at"] is not None


async def test_lowest_tier_is_max_priority(memdb):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim = _add_sim()
    await eng.evaluate_reading(sim, _info(0.05))
    assert sender.calls[-1]["priority"] == "max"


async def test_spike_rule(memdb):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim = _add_sim()
    # Mirror the poller: record the reading, then evaluate. High point + a
    # sharp drop within the window.
    models.record_balance(sim["id"], balance_raw=5.0, last_update=None,
                           last_mcc=None, last_mnc=None, used=True)
    models.record_balance(sim["id"], balance_raw=4.0, last_update=None,
                           last_mcc=None, last_mnc=None, used=True)
    await eng._check_spike(sim["id"], sim["name"], 4.0)  # 1.0 drop > 0.5 threshold
    assert any("usage spike" in t for t in sender.kinds_titles())

    # Cooldown: an immediate second spike does not re-fire.
    before = len(sender.calls)
    models.record_balance(sim["id"], balance_raw=3.0, last_update=None,
                           last_mcc=None, last_mnc=None, used=True)
    await eng._check_spike(sim["id"], sim["name"], 3.0)
    assert len(sender.calls) == before


async def test_noise_does_not_trip_spike(memdb):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim = _add_sim()
    models.record_balance(sim["id"], balance_raw=5.00, last_update=None,
                           last_mcc=None, last_mnc=None, used=True)
    models.record_balance(sim["id"], balance_raw=4.99, last_update=None,
                           last_mcc=None, last_mnc=None, used=True)
    await eng._check_spike(sim["id"], sim["name"], 4.99)  # 0.01 < noise floor
    assert sender.calls == []


async def test_auth_failure_then_recovery(memdb):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim = _add_sim()

    await eng.on_auth_failure(sim, "token rejected")
    assert sender.calls[-1]["title"] == "test: authentication failed"
    assert sender.calls[-1]["priority"] == "max"

    # Repeated auth failure does not spam.
    before = len(sender.calls)
    await eng.on_auth_failure(sim, "token rejected")
    assert len(sender.calls) == before

    # A successful read clears state (auth alone doesn't send a recovery msg
    # unless an outage was announced).
    await eng._handle_recovery(sim)
    state = models.get_alert_state(sim["id"])
    assert state["auth_notified"] == 0


async def test_outage_waits_for_window_then_recovers(memdb, monkeypatch):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim = _add_sim()
    appconfig.set("outage_window", 600)

    t0 = datetime(2026, 6, 11, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(alerts, "_now", lambda: t0)
    await eng.on_outage(sim, "network error")
    assert sender.calls == []  # within window, no alert yet

    # 11 minutes later the outage persists -> alert.
    monkeypatch.setattr(alerts, "_now", lambda: t0 + timedelta(minutes=11))
    await eng.on_outage(sim, "network error")
    assert sender.calls[-1]["title"] == "test: polling failing"

    # Recovery announced once the next read succeeds.
    await eng._handle_recovery(sim)
    assert sender.calls[-1]["title"] == "test: polling recovered"


async def test_expiry_warning_once(memdb, monkeypatch):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sid = models.add_sim("test", "tok")
    models.update_sim_meta(sid, paidby="2026-06-15T00:00:00.000Z")
    sim = models.get_sim(sid)

    monkeypatch.setattr(alerts, "_now",
                        lambda: datetime(2026, 6, 11, tzinfo=timezone.utc))
    await eng.check_expiry(sim)
    assert sender.calls[-1]["title"] == "test: service expiring"
    before = len(sender.calls)
    await eng.check_expiry(sim)
    assert len(sender.calls) == before  # not repeated for same paid-by date


async def test_daily_summary_once_per_day(memdb, monkeypatch):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sid = models.add_sim("test", "tok")
    models.record_balance(sid, balance_raw=3.21, last_update=None,
                          last_mcc=None, last_mnc=None, used=True)
    appconfig.set("daily_summary_time", "09:00")
    monkeypatch.setattr(alerts, "_now",
                        lambda: datetime(2026, 6, 11, 9, 5, tzinfo=timezone.utc))
    await eng.maybe_daily_summary()
    assert any("Daily balance summary" in t for t in sender.kinds_titles())
    before = len(sender.calls)
    await eng.maybe_daily_summary()
    assert len(sender.calls) == before  # only once per day


async def test_daily_summary_honours_timezone(memdb, monkeypatch):
    sender = FakeSender()
    eng = AlertEngine(sender)
    sid = models.add_sim("test", "tok")
    models.record_balance(sid, balance_raw=3.21, last_update=None,
                          last_mcc=None, last_mnc=None, used=True)
    appconfig.set("daily_summary_time", "09:00")
    appconfig.set("daily_summary_tz", "America/New_York")  # EDT (UTC-4) in June

    # 12:00 UTC == 08:00 New York → before the 09:00 local target, no summary.
    monkeypatch.setattr(alerts, "_now",
                        lambda: datetime(2026, 6, 11, 12, 0, tzinfo=timezone.utc))
    await eng.maybe_daily_summary()
    assert not sender.calls

    # 13:05 UTC == 09:05 New York → at/after the local target, summary fires.
    monkeypatch.setattr(alerts, "_now",
                        lambda: datetime(2026, 6, 11, 13, 5, tzinfo=timezone.utc))
    await eng.maybe_daily_summary()
    assert any("Daily balance summary" in t for t in sender.kinds_titles())


# ---------------------------------------------------------------------------
# Coalescing (NotifyBuffer) tests — issue #13
# ---------------------------------------------------------------------------

def _add_named_sim(name: str) -> object:
    sid = models.add_sim(name, f"tok-{name}")
    return models.get_sim(sid)


async def _run_buffered(eng: AlertEngine, sender, coro):
    """Run *coro* (an async thunk) inside a buffer cycle and flush."""
    buf = NotifyBuffer()
    eng.set_buffer(buf)
    try:
        await coro()
    finally:
        eng.set_buffer(None)
    await buf.flush(sender)


async def test_single_outage_message_is_byte_identical(memdb, monkeypatch):
    """Single SIM outage inside a buffered cycle → same title/body as today."""
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim = _add_named_sim("travel")
    appconfig.set("outage_window", 0)  # fire immediately

    t0 = datetime(2026, 6, 11, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(alerts, "_now", lambda: t0)

    async def _run():
        await eng.on_outage(sim, "network error")

    await _run_buffered(eng, sender, _run)

    # Exactly one push.
    assert len(sender.calls) == 1
    # Message byte-identical to the original single-SIM path.
    assert sender.calls[0]["title"] == "travel: polling failing"
    assert "Cannot reach silent.link" in sender.calls[0]["body"]


async def test_global_outage_coalesces_to_one_push(memdb, monkeypatch):
    """Multiple SIMs failing in one cycle → exactly ONE push, combined title."""
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim_a = _add_named_sim("alpha")
    sim_b = _add_named_sim("beta")
    sim_c = _add_named_sim("gamma")
    appconfig.set("outage_window", 0)  # fire immediately

    t0 = datetime(2026, 6, 11, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(alerts, "_now", lambda: t0)

    async def _run():
        for sim in (sim_a, sim_b, sim_c):
            await eng.on_outage(sim, "connection refused")

    await _run_buffered(eng, sender, _run)

    # Exactly ONE outbound push (three SIMs, one notification).
    assert len(sender.calls) == 1
    title = sender.calls[0]["title"]
    assert "3" in title
    assert "silent.link" in title.lower() or "SIM" in title

    # Per-SIM state updated: each SIM has outage_notified=1.
    for sim in (sim_a, sim_b, sim_c):
        state = models.get_alert_state(sim["id"])
        assert state["outage_notified"] == 1, f"outage_notified not set for {sim['name']}"


async def test_global_outage_per_sim_event_log(memdb, monkeypatch):
    """Buffered outage cycle still writes individual event-log rows per SIM."""
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim_a = _add_named_sim("simA")
    sim_b = _add_named_sim("simB")
    appconfig.set("outage_window", 0)

    t0 = datetime(2026, 6, 11, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(alerts, "_now", lambda: t0)

    async def _run():
        await eng.on_outage(sim_a, "timeout")
        await eng.on_outage(sim_b, "timeout")

    await _run_buffered(eng, sender, _run)

    # Event log has one row per SIM (not one combined row).
    events = models.recent_events(20)
    outage_events = [e for e in events if e["kind"] == "outage"]
    assert len(outage_events) == 2
    event_names = {e["sim_name"] for e in outage_events}
    assert event_names == {"simA", "simB"}


async def test_multi_sim_low_balance_coalesces(memdb):
    """Multiple SIMs tripping low-balance in one cycle → single combined push."""
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim_a = _add_named_sim("Travel")
    sim_b = _add_named_sim("Backup")
    sim_c = _add_named_sim("Home")

    # All three drop below $1 (which is a "high" tier) and $0.5 ("high") tier.
    # sim_c drops all the way to $0.20, crossing $0.25 ("max") — worst severity.
    async def _run():
        await eng.evaluate_reading(sim_a, _info(0.88))   # crosses 1.0 and lower
        await eng.evaluate_reading(sim_b, _info(0.42))
        await eng.evaluate_reading(sim_c, _info(0.20))   # crosses 0.25 (max priority)

    await _run_buffered(eng, sender, _run)

    # Only one push for low_balance (plus possibly one for recovery, which there
    # won't be since none had outage_notified set).
    low_calls = [c for c in sender.calls if "low" in c["title"].lower() or "SIM" in c["title"]]
    assert len(low_calls) == 1, f"expected 1 low_balance push, got {len(sender.calls)}: {sender.calls}"

    combined = low_calls[0]
    # Priority driven by worst member (sim_c at $0.20 crosses $0.25 tier → max).
    assert combined["priority"] == "max"
    # All three SIM names appear somewhere.
    for name in ("Travel", "Backup", "Home"):
        assert name in combined["title"] or name in combined["body"], \
            f"{name} not mentioned in combined alert"

    # Per-SIM fired_tiers still updated individually.
    for sim in (sim_a, sim_b, sim_c):
        tiers = models.get_fired_tiers(sim["id"])
        assert len(tiers) > 0, f"no tiers fired for {sim['name']}"


async def test_single_low_balance_message_is_byte_identical(memdb):
    """Single SIM low-balance in a buffered cycle → title/body identical to today."""
    sender_direct = FakeSender()
    eng_direct = AlertEngine(sender_direct)
    sim_direct = _add_named_sim("direct")

    # Capture the un-buffered (today's) message.
    await eng_direct.evaluate_reading(sim_direct, _info(2.50))
    assert sender_direct.calls, "expected a low_balance alert"
    expected_title = sender_direct.calls[-1]["title"]
    expected_body = sender_direct.calls[-1]["body"]

    # Now replay through the buffer with a fresh SIM.
    sender_buf = FakeSender()
    eng_buf = AlertEngine(sender_buf)
    sim_buf = _add_named_sim("direct2")

    async def _run():
        await eng_buf.evaluate_reading(sim_buf, _info(2.50))

    await _run_buffered(eng_buf, sender_buf, _run)

    assert len(sender_buf.calls) == 1
    # Title and body must be byte-for-byte identical (modulo the SIM name).
    # Replace the sim name to make them comparable.
    def norm(s: str) -> str:
        return s.replace("direct2", "direct")

    assert norm(sender_buf.calls[0]["title"]) == expected_title
    assert norm(sender_buf.calls[0]["body"]) == expected_body


async def test_recovery_coalesces_for_multiple_sims(memdb, monkeypatch):
    """Recovery messages for multiple SIMs in one cycle → one combined push."""
    sender = FakeSender()
    eng = AlertEngine(sender)
    sim_a = _add_named_sim("recA")
    sim_b = _add_named_sim("recB")

    # Mark both SIMs as having had an outage that was announced.
    for sim in (sim_a, sim_b):
        models.update_alert_state(
            sim["id"],
            outage_notified=1,
            fail_since="2026-06-11T11:00:00+00:00",
            fail_count=3,
        )

    async def _run():
        # A successful read triggers recovery.
        await eng.evaluate_reading(sim_a, _info(5.0))
        await eng.evaluate_reading(sim_b, _info(4.5))

    await _run_buffered(eng, sender, _run)

    recovery_calls = [c for c in sender.calls if "recover" in c["title"].lower()]
    assert len(recovery_calls) == 1, \
        f"expected 1 recovery push, got: {[c['title'] for c in sender.calls]}"
    body = recovery_calls[0]["body"]
    assert "recA" in body or "recA" in recovery_calls[0]["title"]
    assert "recB" in body or "recB" in recovery_calls[0]["title"]

    # Per-SIM state reset.
    for sim in (sim_a, sim_b):
        state = models.get_alert_state(sim["id"])
        assert state["outage_notified"] == 0
        assert state["fail_count"] == 0


# ---------------------------------------------------------------------------
# Regression tests — issue #13 delivery contract (fire-once state on flush failure)
# ---------------------------------------------------------------------------


class FailingBufferedSender:
    """Always returns NotifyResult(False) — simulates a 429 / timeout at flush time."""

    def __init__(self):
        self.calls = 0

    async def __call__(self, title, body, priority="default", tags=None):
        self.calls += 1
        return NotifyResult(False, "ntfy HTTP 429")


async def _run_buffered_with_sender(eng: AlertEngine, sender, coro):
    """Run *coro* inside a buffer cycle and flush with the given sender.

    Unlike _run_buffered, the sender is used for the flush (not the engine's
    default sender), matching the pattern in Poller._tick().
    """
    buf = NotifyBuffer()
    eng.set_buffer(buf)
    try:
        await coro()
    finally:
        eng.set_buffer(None)
    await buf.flush(sender)


async def test_buffered_outage_flush_failure_leaves_state_unset(memdb, monkeypatch):
    """Coalesced outage flush fails → outage_notified stays 0 so alert retries."""
    failing_sender = FailingBufferedSender()
    eng = AlertEngine(failing_sender)  # engine sender not used for flush in buffered
    sim_a = _add_named_sim("outA")
    sim_b = _add_named_sim("outB")
    appconfig.set("outage_window", 0)  # fire immediately

    t0 = datetime(2026, 6, 11, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(alerts, "_now", lambda: t0)

    async def _run():
        await eng.on_outage(sim_a, "network error")
        await eng.on_outage(sim_b, "network error")

    await _run_buffered_with_sender(eng, failing_sender, _run)

    # The flush was attempted (one coalesced push for two SIMs).
    assert failing_sender.calls == 1

    # Fire-once state must be UNSET — both SIMs must retry on the next poll.
    for sim in (sim_a, sim_b):
        state = models.get_alert_state(sim["id"])
        assert state["outage_notified"] == 0, \
            f"outage_notified should be 0 after failed flush for {sim['name']}"


async def test_buffered_outage_flush_success_commits_state(memdb, monkeypatch):
    """Coalesced outage flush succeeds → outage_notified is set for each SIM."""
    ok_sender = FakeSender()
    eng = AlertEngine(ok_sender)
    sim_a = _add_named_sim("okA")
    sim_b = _add_named_sim("okB")
    appconfig.set("outage_window", 0)

    t0 = datetime(2026, 6, 11, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(alerts, "_now", lambda: t0)

    async def _run():
        await eng.on_outage(sim_a, "network error")
        await eng.on_outage(sim_b, "network error")

    await _run_buffered_with_sender(eng, ok_sender, _run)

    assert ok_sender.calls  # at least one push sent
    for sim in (sim_a, sim_b):
        state = models.get_alert_state(sim["id"])
        assert state["outage_notified"] == 1, \
            f"outage_notified should be 1 after successful flush for {sim['name']}"


async def test_buffered_low_balance_flush_failure_leaves_tiers_unset(memdb):
    """Coalesced low_balance flush fails → fired_tiers stays empty so alert retries."""
    failing_sender = FailingBufferedSender()
    eng = AlertEngine(failing_sender)
    sim_a = _add_named_sim("lbA")
    sim_b = _add_named_sim("lbB")

    async def _run():
        await eng.evaluate_reading(sim_a, _info(0.88))  # crosses $1.00 tier
        await eng.evaluate_reading(sim_b, _info(0.42))  # crosses $1.00 and $0.50 tier

    await _run_buffered_with_sender(eng, failing_sender, _run)

    # Flush was attempted.
    assert failing_sender.calls == 1

    # Newly-crossed tiers must NOT be persisted — alerts must retry.
    for sim in (sim_a, sim_b):
        tiers = models.get_fired_tiers(sim["id"])
        assert tiers == [], \
            f"fired_tiers should be empty after failed flush for {sim['name']}, got {tiers}"


async def test_buffered_low_balance_flush_success_commits_tiers(memdb):
    """Coalesced low_balance flush succeeds → fired_tiers updated for each SIM."""
    ok_sender = FakeSender()
    eng = AlertEngine(ok_sender)
    sim_a = _add_named_sim("lbOkA")
    sim_b = _add_named_sim("lbOkB")

    async def _run():
        await eng.evaluate_reading(sim_a, _info(0.88))
        await eng.evaluate_reading(sim_b, _info(0.42))

    await _run_buffered_with_sender(eng, ok_sender, _run)

    for sim in (sim_a, sim_b):
        tiers = models.get_fired_tiers(sim["id"])
        assert len(tiers) > 0, \
            f"fired_tiers should be non-empty after successful flush for {sim['name']}"


async def test_single_alert_buffered_flush_failure_retries(memdb, monkeypatch):
    """Single-SIM buffered path: flush fails → fire-once state unset → retries next poll."""
    failing_sender = FailingBufferedSender()
    eng = AlertEngine(failing_sender)
    sim = _add_named_sim("retryMe")
    appconfig.set("outage_window", 0)

    t0 = datetime(2026, 6, 11, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(alerts, "_now", lambda: t0)

    # First buffered cycle: flush fails.
    async def _run():
        await eng.on_outage(sim, "connection refused")

    await _run_buffered_with_sender(eng, failing_sender, _run)
    assert failing_sender.calls == 1
    state = models.get_alert_state(sim["id"])
    assert state["outage_notified"] == 0, "state must be unset after single-alert flush failure"

    # Second buffered cycle: flush succeeds (swap in a working sender).
    ok_sender = FakeSender()
    # Re-fetch sim so state is fresh; the second on_outage increments fail_count but
    # outage_notified is still 0, so the alert re-fires.
    fresh_sim = models.get_sim(sim["id"])
    async def _run2():
        await eng.on_outage(fresh_sim, "connection refused")

    await _run_buffered_with_sender(eng, ok_sender, _run2)
    state = models.get_alert_state(sim["id"])
    assert state["outage_notified"] == 1, "state must be set after successful retry flush"
