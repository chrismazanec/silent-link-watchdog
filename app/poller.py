"""Adaptive background poller.

One asyncio task in the web process. Each tick polls every enabled SIM, records
the balance, and runs the alert engine. The tick interval adapts: it runs at the
slow baseline, drops to the fast interval whenever any SIM shows real movement
(a drop beyond the FX noise floor), and decays back to slow after a configured
number of quiet ticks.

The token is never logged — only the SIM name and a token fingerprint.
"""

from __future__ import annotations

import asyncio
import logging
import time

from . import appconfig, metrics, models
from .alerts import AlertEngine, NotifyBuffer
from .config import Settings
from .silentlink import (
    AuthError,
    BalanceInfo,
    RateLimited,
    SilentLinkError,
    make_client,
    token_fingerprint,
)

log = logging.getLogger("silentlink.poller")


class Poller:
    def __init__(self, settings: Settings, engine: AlertEngine | None = None):
        self.settings = settings
        self.engine = engine or AlertEngine()
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._interval = int(appconfig.get("poll_interval_slow"))
        self._quiet = 0
        self.last_tick_at: float | None = None
        self.next_poll_at: float | None = None   # epoch; when the current wait ends

    @property
    def current_interval(self) -> int:
        return self._interval

    def request_stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def poll_now(self) -> None:
        """Interrupt the current sleep and poll immediately."""
        self._wake.set()

    async def run(self) -> None:
        log.info("poller starting (mock=%s)", self.settings.mock)
        # One client for the loop lifetime (keeps the connection pool warm).
        client = make_client(self.settings)
        try:
            while not self._stop.is_set():
                try:
                    await self._tick(client)
                except Exception:  # never let the loop die
                    log.exception("poll tick failed")
                await self._sleep(self._interval)
        finally:
            await client.aclose()
            log.info("poller stopped")

    async def _sleep(self, seconds: float) -> None:
        """Sleep, but wake early on stop or an explicit poll-now request."""
        self.next_poll_at = time.time() + max(1.0, seconds)
        self._wake.clear()
        stop_task = asyncio.create_task(self._stop.wait())
        wake_task = asyncio.create_task(self._wake.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_task, wake_task}, timeout=max(1.0, seconds),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (stop_task, wake_task):
                if not t.done():
                    t.cancel()

    async def _tick(self, client) -> None:
        self.last_tick_at = time.time()
        sims = models.list_sims(include_disabled=False)
        movement = False

        # Coalescing buffer: alerts collected across all SIMs in this cycle are
        # emitted as one push per kind at the end (see alerts.NotifyBuffer).
        buf = NotifyBuffer()
        self.engine.set_buffer(buf)
        try:
            for sim in sims:
                try:
                    moved = await self._poll_sim(client, sim)
                    movement = movement or moved
                except RateLimited as e:
                    metrics.poll_total.labels(sim_id=str(sim["id"]), outcome="rate_limited").inc()
                    wait = min(float(e.reset_seconds or 60), 900.0)
                    log.warning("rate limited on sim %s; backing off %.0fs", sim["id"], wait)
                    await self._sleep(wait)
                except AuthError as e:
                    metrics.poll_total.labels(sim_id=str(sim["id"]), outcome="auth_error").inc()
                    log.warning("auth failure sim=%s fp=%s", sim["id"], token_fingerprint(sim["token"]))
                    await self.engine.on_auth_failure(sim, str(e))
                except SilentLinkError as e:
                    metrics.poll_total.labels(sim_id=str(sim["id"]), outcome="error").inc()
                    log.warning("poll error sim=%s: %s", sim["id"], e)
                    await self.engine.on_outage(sim, str(e))

                await self.engine.check_expiry(sim)

            await self.engine.maybe_daily_summary()
        finally:
            # Always detach the buffer before flushing so any re-entrant _fire()
            # calls (none currently, but defensive) use the unbuffered path.
            self.engine.set_buffer(None)
            await buf.flush(self.engine._send)

        self._adapt(movement)

    async def _poll_sim(self, client, sim) -> bool:
        sim_id = sim["id"]
        imsi = sim["imsi"]

        # Resolve/refresh order metadata when we lack an IMSI or paid-by date.
        if not imsi or not sim["paidby"]:
            order = await client.get_order(sim["token"])
            imsi = order.imsi
            models.update_sim_meta(
                sim_id, imsi=order.imsi, plan_name=order.plan_name,
                paidby=order.paidby, activated=order.activated,
            )

        prev = models.latest_balance(sim_id)
        info: BalanceInfo = await client.get_balance(sim["token"], imsi)

        models.update_sim_meta(sim_id, msisdn=info.msisdn, iccid=info.iccid)
        models.record_balance(
            sim_id, balance_raw=info.balance_raw, last_update=info.last_update,
            last_mcc=info.last_mcc, last_mnc=info.last_mnc, used=info.used,
        )

        metrics.poll_total.labels(sim_id=str(sim_id), outcome="success").inc()
        metrics.balance_gauge.labels(sim=sim["name"], sim_id=str(sim_id)).set(round(info.balance_raw, 2))
        metrics.last_poll_ts.labels(sim_id=str(sim_id)).set(time.time())

        # Re-fetch the row so the engine sees freshly-written metadata.
        fresh = models.get_sim(sim_id)
        await self.engine.evaluate_reading(fresh, info)

        noise = float(appconfig.get("noise_floor"))
        if prev is not None:
            return (prev["balance_raw"] - info.balance_raw) > noise
        return False

    def _adapt(self, movement: bool) -> None:
        slow = int(appconfig.get("poll_interval_slow"))
        fast = int(appconfig.get("poll_interval_fast"))
        decay = int(appconfig.get("fast_decay_polls"))
        if movement:
            self._interval = fast
            self._quiet = 0
        elif self._interval == fast:
            self._quiet += 1
            if self._quiet >= decay:
                self._interval = slow
                self._quiet = 0
        else:
            self._interval = slow
