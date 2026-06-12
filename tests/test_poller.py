import pytest

from app import models
from app.alerts import AlertEngine
from app.config import Settings
from app.poller import Poller
from app.silentlink import MockClient


def _poller(memdb):
    return Poller(Settings(), engine=AlertEngine(sender=_noop))


async def _noop(*a, **k):
    from app.notify import NotifyResult
    return NotifyResult(True)


def test_adaptive_interval(memdb):
    p = Poller(Settings(), engine=AlertEngine(sender=_noop))
    slow = p._interval

    p._adapt(True)
    assert p._interval == 60          # fast on movement
    # Quiet ticks decay back to slow after fast_decay_polls (default 3).
    p._adapt(False)
    p._adapt(False)
    assert p._interval == 60
    p._adapt(False)
    assert p._interval == slow == 900


async def test_poll_sim_records_balance_via_mock(memdb):
    p = Poller(Settings(), engine=AlertEngine(sender=_noop))
    sid = models.add_sim("mock-sim", "tok")
    client = MockClient()

    sim = models.get_sim(sid)
    await p._poll_sim(client, sim)

    # IMSI + plan resolved from /order, balance recorded.
    refreshed = models.get_sim(sid)
    assert refreshed["imsi"]
    assert refreshed["plan_name"] == "DATA.PLUS"
    latest = models.latest_balance(sid)
    assert latest is not None and latest["balance_raw"] > 0


async def test_poll_sim_detects_movement(memdb):
    p = Poller(Settings(), engine=AlertEngine(sender=_noop))
    sid = models.add_sim("mock-sim", "tok")
    client = MockClient(start_balance=5.0, drain_per_call=1.0)
    sim = models.get_sim(sid)

    await p._poll_sim(client, sim)            # first reading, no prior -> False
    moved = await p._poll_sim(client, models.get_sim(sid))
    assert moved is True                       # 1.0 drain >> noise floor
