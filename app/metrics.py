"""Prometheus metrics. Exposed unauthenticated at /metrics (cluster-internal)."""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, generate_latest

REGISTRY = CollectorRegistry()

balance_gauge = Gauge(
    "silentlink_balance_usd",
    "Last observed balance (rounded USD) per SIM",
    ["sim", "sim_id"],
    registry=REGISTRY,
)
poll_total = Counter(
    "silentlink_polls_total",
    "Balance polls attempted, by outcome",
    ["sim_id", "outcome"],  # success | error | auth_error | rate_limited
    registry=REGISTRY,
)
alerts_total = Counter(
    "silentlink_alerts_total",
    "Notifications delivered, by kind",
    ["sim_id", "kind"],
    registry=REGISTRY,
)
alert_deliveries_failed_total = Counter(
    "silentlink_alert_deliveries_failed_total",
    "Notification delivery failures (will be retried next poll), by kind",
    ["sim_id", "kind"],
    registry=REGISTRY,
)
notifications_total = Counter(
    "silentlink_notifications_total",
    "Notification send attempts, by backend and outcome",
    ["backend", "outcome"],  # backend: ntfy | webhook; outcome: sent | failed
    registry=REGISTRY,
)
topups_total = Counter(
    "silentlink_topups_total",
    "Top-up invoices, by outcome",
    ["outcome"],  # created | settled | failed
    registry=REGISTRY,
)
last_poll_ts = Gauge(
    "silentlink_last_successful_poll_timestamp",
    "Unix time of last successful poll per SIM",
    ["sim_id"],
    registry=REGISTRY,
)


def render() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
