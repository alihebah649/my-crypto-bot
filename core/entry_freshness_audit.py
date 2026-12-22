from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any


_VALID_STATES = {"FRESH", "RECENT", "STALE", "UNKNOWN"}


def audit_5m_entry_freshness(
    *,
    candles_5m: list[dict[str, Any]],
    captured_at: float | None = None,
    cache_timestamp: float | None = None,
    cache_ttl_seconds: float | None = None,
) -> dict[str, Any]:
    """Return freshness metadata for a 5m strategy snapshot.

    Explicitly unconfirmed rows are removed first, matching the strategy's
    candle selector. The latest remaining row is then checked against its
    close timestamp to determine whether it is still forming. The separate
    ``entry_execution_freshness_allowed`` helper uses this metadata as a
    narrow data-integrity guard.
    """
    now = float(captured_at if captured_at is not None else time.time())
    result: dict[str, Any] = {
        "available": False,
        "state": "UNKNOWN",
        "captured_at": now,
        "raw_candle_count": len(candles_5m),
        "latest_raw_open_time_ms": None,
        "latest_raw_close_time_ms": None,
        "decision_candle_open_time_ms": None,
        "decision_candle_close_time_ms": None,
        "decision_candle_age_seconds": None,
        "latest_raw_candle_open": False,
        "cache_timestamp": cache_timestamp,
        "cache_age_seconds": None,
        "cache_ttl_seconds": cache_ttl_seconds,
        "cache_expired": None,
    }
    if not candles_5m:
        return result

    # Keep freshness aligned with the strategy: an explicitly unconfirmed
    # candle is not a decision candle, even if its nominal close timestamp is
    # already in the past (for example, after a dropped WebSocket confirm event).
    verified_rows = [
        row for row in candles_5m
        if not (
            isinstance(row, Mapping)
            and (
                ("is_closed" in row and not isinstance(row.get("is_closed"), bool))
                or row.get("is_closed") is False
            )
        )
    ]
    if not verified_rows:
        return result

    latest = verified_rows[-1]
    latest_open = latest.get("open_time")
    latest_close = latest.get("close_time")
    result["latest_raw_open_time_ms"] = latest_open
    result["latest_raw_close_time_ms"] = latest_close

    if latest_close is not None:
        try:
            result["latest_raw_candle_open"] = now * 1000.0 <= float(latest_close)
        except (TypeError, ValueError):
            result["latest_raw_candle_open"] = False

    # After removing explicitly unconfirmed rows, the strategy uses the last
    # row only when its close timestamp proves it has completed.
    if result["latest_raw_candle_open"]:
        if len(verified_rows) < 2:
            return result
        decision = verified_rows[-2]
    else:
        decision = verified_rows[-1]
    decision_open = decision.get("open_time")
    decision_close = decision.get("close_time")
    result["decision_candle_open_time_ms"] = decision_open
    result["decision_candle_close_time_ms"] = decision_close
    if decision_close is not None:
        try:
            result["decision_candle_age_seconds"] = round(
                max(0.0, now - float(decision_close) / 1000.0), 3
            )
        except (TypeError, ValueError):
            pass

    if cache_timestamp is not None:
        try:
            age = max(0.0, now - float(cache_timestamp))
            result["cache_age_seconds"] = round(age, 3)
            if cache_ttl_seconds is not None:
                result["cache_expired"] = age >= float(cache_ttl_seconds)
        except (TypeError, ValueError):
            pass

    if decision_close is None:
        result["state"] = "UNKNOWN"
    elif result["cache_expired"] is True:
        result["state"] = "STALE"
    elif result["decision_candle_age_seconds"] is not None and result["decision_candle_age_seconds"] <= 90.0:
        result["state"] = "FRESH"
    elif result["decision_candle_age_seconds"] <= 330.0:
        result["state"] = "RECENT"
    else:
        result["state"] = "STALE"

    result["available"] = result["state"] in _VALID_STATES
    return result


def entry_execution_freshness_allowed(audit: dict[str, Any] | None, trade_mode: str) -> bool:
    """Legacy/main entry gate; retain its established SCALP-only stale veto."""
    mode = str(trade_mode or "").upper()
    state = str((audit or {}).get("state") or "").upper()
    return not (mode == "SCALP" and state == "STALE")


def hosted_paper_entry_freshness_allowed(
    audit: dict[str, Any] | None,
    trade_mode: str,
) -> bool:
    """Require known, non-stale 5m decision data for both hosted Paper lanes.

    5m is the SCALP trigger and the SWING confirmation. This stricter rule is
    scoped to the independent hosted Paper labs and does not alter MAIN's
    existing entry-gate contract.
    """
    mode = str(trade_mode or "").upper()
    state = str((audit or {}).get("state") or "").upper()
    if mode not in {"SCALP", "SWING"}:
        return False
    return state in {"FRESH", "RECENT"}
