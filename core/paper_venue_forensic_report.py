"""Read-only linked Paper evidence for one independently hosted venue."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from .paper_entry_outcome_forensics import build_linked_entry_outcome_analysis


def build_linked_venue_paper_report(
    venue: str,
    outcomes_store: Any,
    captures_store: Any,
    *,
    start_utc: str,
    end_utc: str,
    deployment_cutoff_utc: str | None = None,
    comparison_window_end_utc: str | None = None,
) -> dict[str, Any]:
    """Read windowed outcomes first, then only captures referenced by those outcomes."""
    venue_name = str(venue or "").strip().upper()
    if venue_name not in {"BYBIT", "OKX"}:
        raise ValueError(f"unsupported standalone Paper venue: {venue_name or 'EMPTY'}")
    if outcomes_store is None or not callable(getattr(outcomes_store, "read_time_range", None)):
        raise RuntimeError("PAPER_OUTCOME_STORE_UNAVAILABLE")
    if captures_store is None or not callable(getattr(captures_store, "read_by_payload_values", None)):
        raise RuntimeError("ENTRY_CAPTURE_STORE_UNAVAILABLE")

    outcomes = outcomes_store.read_time_range("closed_at_utc", start_utc, end_utc)
    if getattr(outcomes_store, "last_error", None):
        raise RuntimeError("PAPER_OUTCOME_READ_FAILED")

    position_ids = {
        str(row.get("position_id") or "").strip()
        for row in outcomes
        if isinstance(row, Mapping) and str(row.get("position_id") or "").strip()
    }
    captures = captures_store.read_by_payload_values("position_id", position_ids)
    if getattr(captures_store, "last_error", None):
        raise RuntimeError("ENTRY_CAPTURE_READ_FAILED")

    report = build_linked_entry_outcome_analysis(
        venue_name,
        outcomes,
        captures,
        deployment_cutoff_utc=deployment_cutoff_utc,
        comparison_window_end_utc=comparison_window_end_utc,
    )
    report["report_source"] = "VENUE_SCOPED_SHARED_NEON_EVIDENCE"
    report["capture_read_policy"] = "ONLY_ENTRY_CAPTURES_REFERENCED_BY_WINDOWED_CLOSED_OUTCOMES"
    return report


def build_venue_shadow_experiment_report(
    venue: str,
    outcomes_store: Any,
    captures_store: Any,
    *,
    window_days: int = 90,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return one venue's four classifier rules and Net-Floor progress in one response."""
    if int(window_days) < 1:
        raise ValueError("WINDOW_DAYS_MUST_BE_POSITIVE")
    end = now or datetime.now(timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    end = end.astimezone(timezone.utc)
    start = end - timedelta(days=int(window_days))
    start_text = start.isoformat()
    end_text = end.isoformat()

    venue_report = build_linked_venue_paper_report(
        venue,
        outcomes_store,
        captures_store,
        start_utc=start_text,
        end_utc=end_text,
    )
    venue_name = str(venue or "").strip().upper()
    return {
        "available": True,
        "mode": "PAPER_ONLY",
        "window_days": int(window_days),
        "window_start_utc": start_text,
        "window_end_utc": end_text,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "venue": venue_name,
        "venues": {venue_name: venue_report},
        "classification_shadow": {
            "sample_target_per_rule_venue_trade_mode": 50,
            "accounting": (
                "PAPER_OUTCOME.realized_pnl is already net of recorded fees; "
                "do not subtract fees again."
            ),
            "by_venue": {venue_name: venue_report["classification_shadow"]},
        },
        "net_floor_sample_progress": {
            "sample_target_per_venue_and_trade_mode": 50,
            "by_venue": {venue_name: venue_report["net_floor_sample_progress"]},
        },
        "safety": "READ_ONLY_DIAGNOSTICS_NO_STRATEGY_OR_EXECUTION_CHANGES",
        "capture_read_policy": "ONLY_ENTRY_CAPTURES_REFERENCED_BY_WINDOWED_CLOSED_OUTCOMES",
    }


__all__ = [
    "build_linked_venue_paper_report",
    "build_venue_shadow_experiment_report",
]
