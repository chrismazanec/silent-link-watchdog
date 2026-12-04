"""Web-editable application configuration.

These values live in the SQLite ``settings`` table and are edited through the UI.
This module defines the defaults and typed accessors. Anything here can be
changed at runtime without a redeploy — unlike the env-var bootstrap in
``config.py``.
"""

from __future__ import annotations

from typing import Any

from . import db

DEFAULTS: dict[str, Any] = {
    # Polling (seconds). Adaptive: slow baseline, drop to fast when usage is
    # detected, decay back to slow after N quiet polls.
    "poll_interval_slow": 900,     # 15 min
    "poll_interval_fast": 60,      # 1 min
    "fast_decay_polls": 3,         # quiet polls before returning to slow

    # Low-balance ladder (USD). Each fires once; re-armed on top-up.
    "low_balance_tiers": [3.0, 2.0, 1.0, 0.5, 0.25, 0.1],
    # Balance increase (USD) that counts as a top-up and re-arms fired tiers.
    "topup_rearm_delta": 0.10,

    # Spike rule: a drop of >= spike_drop within spike_window seconds fires.
    "spike_drop": 0.5,
    "spike_window": 900,           # 15 min rolling window
    "noise_floor": 0.02,           # ignore sub-noise wobble from FX reconversion
    "spike_cooldown": 1800,        # min seconds between spike alerts per SIM

    # Failure handling.
    "outage_window": 600,          # notify once an outage persists this long (s)

    # paid-by expiry warning (days before paidby date).
    "expiry_warn_days": 7,

    # Daily summary time of day, "HH:MM" in daily_summary_tz. Empty disables.
    "daily_summary_time": "09:00",
    # IANA timezone the summary time is interpreted in. "" = auto (UTC fallback
    # until the settings page detects and stores the browser's zone).
    "daily_summary_tz": "",

    # ntfy.
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",              # must be set before alerts can send
    "ntfy_token": "",             # optional bearer token for protected topics

    # Webhook (generic JSON; Slack/Discord payloads auto-detected from the URL).
    "webhook_url": "",
    "webhook_token": "",          # optional bearer token, generic format only

    # Pushover (https://pushover.net). Both required to enable this backend.
    "pushover_api_token": "",     # app token, from pushover.net/apps
    "pushover_user_key": "",      # user/group key, from the pushover.net dashboard
}

# Default ntfy priority per alert situation. ntfy priorities: 1=min .. 5=max.
PRIORITY = {
    "low_3.0": "default",
    "low_2.0": "default",
    "low_1.0": "high",
    "low_0.5": "high",
    "low_0.25": "max",
    "low_0.1": "max",
    "spike": "high",
    "auth_failure": "max",
    "outage": "default",
    "recovery": "default",
    "summary": "low",
    "expiry": "high",
}


def get(key: str) -> Any:
    return db.get_setting(key, DEFAULTS.get(key))


def set(key: str, value: Any) -> None:
    db.set_setting(key, value)


def as_dict() -> dict[str, Any]:
    """Effective config: defaults overlaid with stored overrides."""
    merged = dict(DEFAULTS)
    merged.update(db.all_settings())
    return merged


def migrate() -> None:
    """One-time conversions for renamed / retyped settings. Idempotent."""
    stored = db.all_settings()
    # daily_summary_hour (int 0-23 | null) -> daily_summary_time ("HH:MM" | "")
    if "daily_summary_time" not in stored and "daily_summary_hour" in stored:
        hour = stored["daily_summary_hour"]
        db.set_setting("daily_summary_time",
                       "" if hour is None else f"{int(hour):02d}:00")


def low_tier_priority(tier: float) -> str:
    return PRIORITY.get(f"low_{tier}", "high")
