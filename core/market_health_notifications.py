"""Transition-only policy for Paper market-health Telegram notifications."""
from __future__ import annotations


def should_notify_market_health(
    *,
    previous_state: str,
    state: str,
    force: bool = False,
) -> bool:
    """Notify once when an outage starts and once when full health returns.

    UNKNOWN -> UP is a normal startup baseline, not a recovery notification.
    UNKNOWN -> non-UP is reported as an initial detected outage.
    All non-UP states belong to the same outage episode, avoiding repeated
    alerts when diagnostic labels change while the feed is still impaired.
    """
    if force:
        return True

    previous = str(previous_state or "UNKNOWN").strip().upper()
    current = str(state or "UNKNOWN").strip().upper()
    if previous == current:
        return False

    if current == "MARKET DATA UP":
        return previous not in {"UNKNOWN", "MARKET DATA UP"}

    return previous in {"UNKNOWN", "MARKET DATA UP"}


__all__ = ["should_notify_market_health"]
