from datetime import datetime, timedelta, timezone

import pytest

from app import alerts, appconfig, models
from app.alerts import AlertEngine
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
    appconfig.set("daily_summary_hour", 9)
    monkeypatch.setattr(alerts, "_now",
                        lambda: datetime(2026, 6, 11, 9, 5, tzinfo=timezone.utc))
    await eng.maybe_daily_summary()
    assert any("Daily balance summary" in t for t in sender.kinds_titles())
    before = len(sender.calls)
    await eng.maybe_daily_summary()
    assert len(sender.calls) == before  # only once per day
