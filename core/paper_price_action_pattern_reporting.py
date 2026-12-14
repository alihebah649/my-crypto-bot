"""Read-only reporting and cross-venue aggregation for price-action shadow evidence."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from typing import Any

PATTERN_SAMPLE_TARGET = 50
PATTERN_CATALOG = [
    "DOUBLE_TOP", "TRIPLE_TOP", "DOUBLE_BOTTOM", "TRIPLE_BOTTOM",
    "HEAD_AND_SHOULDERS", "INVERSE_HEAD_AND_SHOULDERS",
    "RISING_WEDGE", "FALLING_WEDGE",
    "ASCENDING_TRIANGLE", "DESCENDING_TRIANGLE", "SYMMETRICAL_TRIANGLE",
    "RISING_CHANNEL", "FALLING_CHANNEL", "HORIZONTAL_CHANNEL", "RECTANGLE",
    "BULL_FLAG", "BEAR_FLAG", "BULL_PENNANT", "BEAR_PENNANT",
    "FALSE_BREAKOUT", "BREAKOUT_RETEST", "CUP_AND_HANDLE",
]


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and result not in (float("inf"), float("-inf")) else None


def _event_key(row: Mapping[str, Any]) -> tuple[str, str]:
    """Scope event identity to its venue before deduplicating cross-venue rows."""
    venue = str(row.get("venue") or "UNKNOWN").strip().upper() or "UNKNOWN"
    event_id = str(row.get("event_id") or row.get("record_id") or "").strip()
    return venue, event_id


def build_price_action_pattern_report(
    records: Any,
    *,
    sample_target: int = PATTERN_SAMPLE_TARGET,
) -> dict[str, Any]:
    """Aggregate deduplicated events; only completed directional watches are samples."""
    source = [dict(row) for row in records if isinstance(row, Mapping) and str(row.get("record_type") or "").upper() in {"WATCH", "FINAL", "STRUCTURE"}] if isinstance(records, (list, tuple)) else []
    by_identity: dict[tuple[str, str], dict[str, Any]] = {}
    for row in source:
        identity = _event_key(row)
        if identity[1]:
            # A final upsert supersedes the WATCH row for this venue and event only.
            previous = by_identity.get(identity)
            if previous is None or (
                str(row.get("record_type") or "").upper() == "FINAL"
                or str(previous.get("record_type") or "").upper() != "FINAL"
            ):
                by_identity[identity] = row
    rows = list(by_identity.values())

    event_counts = Counter(str(row.get("record_type") or "UNKNOWN").upper() for row in rows)
    status_counts = Counter(str(row.get("status") or "UNKNOWN").upper() for row in rows)
    eligible = [
        row for row in rows
        if str(row.get("record_type") or "").upper() == "FINAL"
        and str(row.get("status") or "").upper() == "COMPLETED"
        and bool(row.get("sample_eligible"))
        and bool(row.get("directional_outcome_measured"))
        and str(row.get("direction") or "").upper() in {"BULLISH", "BEARISH"}
        and _number(row.get("directional_return_after_estimated_cost_percent")) is not None
    ]

    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    venue_events: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        venue = str(row.get("venue") or "UNKNOWN").upper()
        trade_mode = str(row.get("trade_mode") or "CONTEXT").upper()
        timeframe = str(row.get("timeframe") or "UNKNOWN").lower()
        pattern = str(row.get("pattern") or "UNKNOWN").upper()
        venue_events[venue]["unique_events"] += 1
        venue_events[venue][str(row.get("record_type") or "UNKNOWN").upper()] += 1
        if str(row.get("record_type") or "").upper() == "WATCH":
            venue_events[venue]["pending_watches"] += 1
        if str(row.get("record_type") or "").upper() == "STRUCTURE":
            venue_events[venue]["structure_only"] += 1
    for row in eligible:
        key = (
            str(row.get("venue") or "UNKNOWN").upper(),
            str(row.get("trade_mode") or "CONTEXT").upper(),
            str(row.get("timeframe") or "UNKNOWN").lower(),
            str(row.get("pattern") or "UNKNOWN").upper(),
        )
        groups[key].append(row)

    cohorts = []
    for (venue, trade_mode, timeframe, pattern), samples in sorted(groups.items()):
        values = [
            _number(row.get("directional_return_after_estimated_cost_percent"))
            for row in samples
        ]
        values = [value for value in values if value is not None]
        positives = [value for value in values if value > 0]
        negatives = [value for value in values if value < 0]
        flats = [value for value in values if value == 0]
        mfe = [
            value for row in samples
            if (value := _number(row.get("max_favorable_directional_percent"))) is not None
        ]
        mae = [
            value for row in samples
            if (value := _number(row.get("max_adverse_directional_percent"))) is not None
        ]
        count = len(values)
        cohorts.append({
            "cohort": f"{venue}|{trade_mode}|{timeframe}|{pattern}",
            "venue": venue,
            "trade_mode": trade_mode,
            "timeframe": timeframe,
            "pattern": pattern,
            "directional_samples": count,
            "sample_target": int(sample_target),
            "remaining_to_target": max(0, int(sample_target) - count),
            "sample_target_reached": count >= int(sample_target),
            "wins_after_estimated_cost": len(positives),
            "losses_or_no_follow_through": len(negatives) + len(flats),
            "directional_hit_rate_percent": round(len(positives) / count * 100.0, 4) if count else None,
            "average_directional_return_after_estimated_cost_percent": round(sum(values) / count, 8) if count else None,
            "average_max_favorable_directional_percent": round(sum(mfe) / len(mfe), 8) if mfe else None,
            "average_max_adverse_directional_percent": round(sum(mae) / len(mae), 8) if mae else None,
            "approval": "NOT_APPROVED_SHADOW_REVIEW_ONLY",
            "samples": [
                {
                    "event_id": row.get("event_id"),
                    "symbol": row.get("symbol"),
                    "direction": row.get("direction"),
                    "signal_open_time_ms": row.get("signal_open_time_ms"),
                    "completed_at_open_time_ms": row.get("completed_at_open_time_ms"),
                    "directional_return_after_estimated_cost_percent": row.get("directional_return_after_estimated_cost_percent"),
                    "max_favorable_directional_percent": row.get("max_favorable_directional_percent"),
                    "max_adverse_directional_percent": row.get("max_adverse_directional_percent"),
                }
                for row in sorted(
                    samples,
                    key=lambda item: int(_number(item.get("completed_at_open_time_ms")) or 0),
                    reverse=True,
                )[:50]
            ],
        })

    by_venue: dict[str, dict[str, Any]] = {}
    for venue, counter in sorted(venue_events.items()):
        venue_samples = [row for row in eligible if str(row.get("venue") or "UNKNOWN").upper() == venue]
        by_venue[venue] = {
            "unique_events": counter["unique_events"],
            "pending_watches": counter["pending_watches"],
            "structure_only": counter["structure_only"],
            "completed_directional_samples": len(venue_samples),
            "patterns_with_completed_samples": len({
                str(row.get("pattern") or "").upper() for row in venue_samples
            }),
        }

    return {
        "available": True,
        "mode": "PAPER_ONLY",
        "trial_name": "PAPER_PRICE_ACTION_PATTERN",
        "sample_target_per_pattern_cohort": int(sample_target),
        "unique_pattern_events": len(rows),
        "record_types": dict(sorted(event_counts.items())),
        "statuses": dict(sorted(status_counts.items())),
        "completed_directional_samples": len(eligible),
        "pending_watches": sum(1 for row in rows if str(row.get("record_type") or "").upper() == "WATCH"),
        "structure_only_events": sum(1 for row in rows if str(row.get("record_type") or "").upper() == "STRUCTURE"),
        "excluded_final_events": sum(
            1 for row in rows
            if str(row.get("record_type") or "").upper() == "FINAL"
            and not bool(row.get("sample_eligible"))
        ),
        "venues": by_venue,
        "cohorts": cohorts,
        "pattern_catalog": list(PATTERN_CATALOG),
        "interpretation": {
            "sample_unit": "One unique confirmed pattern event per venue, symbol, timeframe, pattern and signal candle/structure identity. Repeated scan cycles do not create new samples.",
            "scalp_swing_split": "5m events are grouped as SCALP, 15m events as SWING, and 1h/4h events as CONTEXT only.",
            "measurement": "Fixed forward directional price-path after the signal candle, using the same venue and timeframe. Estimated round-trip fee is a hurdle only.",
            "bearish_signals": "Bearish follow-through is a downside directional move, not a simulated short or Spot profit.",
            "actual_paper_pnl": "Not included in this report. These are independent shadow price-path observations, not actual Paper trade PnL.",
            "approval": "Reaching 50 samples only makes a cohort eligible for review; it does not approve a pattern or authorize a strategy change.",
            "trading_logic_changed": False,
        },
        "trading_logic_changed": False,
    }


def _read_store(label: str, store: Any) -> list[dict[str, Any]]:
    reader = getattr(store, "read_all", None)
    if not callable(reader):
        raise RuntimeError(f"PAPER_PRICE_ACTION_PATTERN_STORE_UNAVAILABLE:{label}")
    rows = reader()
    if getattr(store, "last_error", None):
        raise RuntimeError(f"PAPER_PRICE_ACTION_PATTERN_STORE_READ_FAILED:{label}")
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def read_price_action_pattern_sources(
    *,
    main_store: Any,
    venue_stores: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Aggregate one MAIN and two standalone venue namespaces, failing closed."""
    records: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    main_rows = [
        row for row in _read_store("MAIN", main_store)
        if str(row.get("record_type") or "").upper() in {"WATCH", "FINAL", "STRUCTURE"}
    ]
    records.extend(main_rows)
    counts["MAIN"] = len(main_rows)
    for venue in ("BYBIT", "OKX"):
        store = venue_stores.get(venue)
        if store is None:
            raise RuntimeError(f"PAPER_PRICE_ACTION_PATTERN_STORE_UNAVAILABLE:{venue}")
        rows = [
            row for row in _read_store(venue, store)
            if str(row.get("record_type") or "").upper() in {"WATCH", "FINAL", "STRUCTURE"}
        ]
        records.extend(rows)
        counts[venue] = len(rows)
    return records, counts


__all__ = [
    "PATTERN_CATALOG",
    "PATTERN_SAMPLE_TARGET",
    "build_price_action_pattern_report",
    "read_price_action_pattern_sources",
]
