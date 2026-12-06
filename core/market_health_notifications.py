"""Transition-only policy for Paper market-health Telegram notifications."""
from __future__ import annotations


def should_notify_market_health(
    *,
    previous_state: str,
    state: str,
    force: bool = False,
) -> bool:
    """Notify only after a healthy baseline exists, on outage and full recovery.

    While the process is starting, UNKNOWN -> any state only establishes the
    initial baseline. This prevents a normal WebSocket warm-up from looking
    like a real outage. Once MARKET DATA UP has been observed, the first move
    away from UP starts an outage episode and the next full UP reports recovery.
    All non-UP states belong to one outage episode, so diagnostic label changes
    do not create repeated Telegram alerts.
    """
    if force:
        return True

    previous = str(previous_state or "UNKNOWN").strip().upper()
    current = str(state or "UNKNOWN").strip().upper()
    if previous == current:
        return False

    if previous == "UNKNOWN":
        return False

    if current == "MARKET DATA UP":
        return True

    return previous == "MARKET DATA UP"


__all__ = ["should_notify_market_health"]
