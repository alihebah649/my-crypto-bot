"""Read-only historical comparison of the former and corrected 3-candle ordering.

The comparison replays only candle windows already frozen in Entry v2 captures.
It does not fetch market data, write evidence, or infer counterfactual PnL.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from math import isfinite
from typing import Any

from multi_timeframe_context import analyze_multi_timeframe_context

_TIMEFRAMES = ("5m", "15m", "1h", "4h")
_TARGET_PATTERNS = frozenset({
    "THREE_BULLISH_ADVANCE",
    "THREE_BEARISH_DECLINE",
})
_MTF_FLAGS = (
    "higher_timeframes_bearish",
    "higher_timeframes_bullish",
    "weak_countertrend_recovery",
    "aligned_bullish",
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def _outcome_capture_id(outcome: Mapping[str, Any]) -> str:
    entry_v2 = _mapping(outcome.get("entry_v2"))
    chain = _mapping(outcome.get("entry_decision_chain"))
    chain_v2 = _mapping(chain.get("entry_v2"))
    brain = _mapping(outcome.get("brain"))
    return str(
        entry_v2.get("capture_id")
        or chain_v2.get("capture_id")
        or brain.get("capture_id")
        or ""
    ).strip()


def _capture_indexes(
    captures: Iterable[Mapping[str, Any]],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    by_id: dict[str, Mapping[str, Any]] = {}
    by_position: dict[str, Mapping[str, Any]] = {}
    for capture in captures:
        capture_id = str(capture.get("capture_id") or "").strip()
        position_id = str(capture.get("position_id") or "").strip()
        if capture_id:
            by_id[capture_id] = capture
        if position_id:
            by_position[position_id] = capture
    return by_id, by_position


def _rollup(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    pnl = [
        value for row in rows
        if (value := _number(row.get("realized_pnl"))) is not None
    ]
    wins = sum(value > 0 for value in pnl)
    losses = sum(value < 0 for value in pnl)
    positive = sum(value for value in pnl if value > 0)
    negative = abs(sum(value for value in pnl if value < 0))
    return {
        "positions": len(rows),
        "positions_with_net_pnl": len(pnl),
        "wins": wins,
        "losses": losses,
        "flat": len(pnl) - wins - losses,
        "win_rate_percent": round(wins / len(pnl) * 100.0, 2) if pnl else None,
        "net_pnl_after_fees": round(sum(pnl), 8) if pnl else None,
        "profit_factor_net": (
            round(positive / negative, 6)
            if negative > 0
            else ("INF" if positive > 0 else None)
        ),
    }


def _valid_candle_windows(capture: Mapping[str, Any]) -> tuple[dict[str, list[dict]], list[str]]:
    raw_windows = _mapping(capture.get("closed_candle_windows"))
    usable: dict[str, list[dict]] = {}
    missing: list[str] = []
    for timeframe in _TIMEFRAMES:
        values = raw_windows.get(timeframe)
        if (
            not isinstance(values, (list, tuple))
            or len(values) < 8
            or not all(isinstance(row, Mapping) for row in values[-8:])
        ):
            missing.append(timeframe)
            continue
        # The analyzer consumes chronological suffixes; capture order is
        # retained exactly and only the final eight closed bars are required.
        usable[timeframe] = [dict(row) for row in values[-8:]]
    return usable, missing


def build_multi_candle_ordering_differential(
    venue: str,
    outcomes: Iterable[Mapping[str, Any]],
    captures: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare legacy-inverted and corrected MTF context on exact entry captures.

    Each closed Paper position is counted at most once. Only exact capture-id
    or position-id joins are accepted; unmatched outcomes are never filled
    from an unrelated capture. PnL is the recorded Paper realized_pnl, already
    net of fees.
    """
    venue_name = str(venue or "").strip().upper()
    if venue_name not in {"MAIN", "BYBIT", "OKX"}:
        raise ValueError(f"unsupported Paper venue: {venue_name or 'EMPTY'}")

    outcome_rows = [dict(row) for row in outcomes if isinstance(row, Mapping)]
    capture_rows = [row for row in captures if isinstance(row, Mapping)]
    by_id, by_position = _capture_indexes(capture_rows)

    seen_positions: set[str] = set()
    duplicate_outcomes = 0
    unmatched_capture = 0
    missing_windows = 0
    malformed_windows = 0
    partial_replays = 0
    full_replays = 0
    analyzed: list[dict[str, Any]] = []
    timeframe_totals: dict[str, dict[str, int]] = {
        timeframe: {
            "evaluated_positions": 0,
            "positions_with_target_pattern_change": 0,
            "legacy_only_three_bullish_advance": 0,
            "corrected_only_three_bullish_advance": 0,
            "legacy_only_three_bearish_decline": 0,
            "corrected_only_three_bearish_decline": 0,
            "frame_bias_changed": 0,
        }
        for timeframe in _TIMEFRAMES
    }
    mtf_bias_transitions: dict[str, int] = defaultdict(int)
    mtf_flag_changes: dict[str, int] = {flag: 0 for flag in _MTF_FLAGS}

    for outcome in outcome_rows:
        position_id = str(outcome.get("position_id") or "").strip()
        capture_id = _outcome_capture_id(outcome)
        identity = position_id or capture_id
        if not identity:
            duplicate_outcomes += 1
            continue
        if identity in seen_positions:
            duplicate_outcomes += 1
            continue
        seen_positions.add(identity)

        capture = by_id.get(capture_id) if capture_id else None
        if capture is None and position_id:
            capture = by_position.get(position_id)
        if capture is None:
            unmatched_capture += 1
            continue

        windows, missing = _valid_candle_windows(capture)
        if not windows:
            missing_windows += 1
            continue
        if missing:
            partial_replays += 1
        else:
            full_replays += 1

        try:
            legacy = analyze_multi_timeframe_context(
                windows,
                _legacy_order_predicates=True,
            )
            corrected = analyze_multi_timeframe_context(windows)
        except (KeyError, TypeError, ValueError, OverflowError):
            malformed_windows += 1
            continue

        old_frames = _mapping(legacy.get("frames"))
        new_frames = _mapping(corrected.get("frames"))
        frame_changes: dict[str, list[str]] = {}
        changed_frame_biases: list[str] = []

        for timeframe in _TIMEFRAMES:
            old_frame = _mapping(old_frames.get(timeframe))
            new_frame = _mapping(new_frames.get(timeframe))
            if not old_frame.get("available") or not new_frame.get("available"):
                continue
            stats = timeframe_totals[timeframe]
            stats["evaluated_positions"] += 1
            old_patterns = set(old_frame.get("patterns", []) or [])
            new_patterns = set(new_frame.get("patterns", []) or [])
            target_delta = sorted((old_patterns ^ new_patterns) & _TARGET_PATTERNS)
            if target_delta:
                frame_changes[timeframe] = target_delta
                stats["positions_with_target_pattern_change"] += 1
            if (
                "THREE_BULLISH_ADVANCE" in old_patterns
                and "THREE_BULLISH_ADVANCE" not in new_patterns
            ):
                stats["legacy_only_three_bullish_advance"] += 1
            if (
                "THREE_BULLISH_ADVANCE" in new_patterns
                and "THREE_BULLISH_ADVANCE" not in old_patterns
            ):
                stats["corrected_only_three_bullish_advance"] += 1
            if (
                "THREE_BEARISH_DECLINE" in old_patterns
                and "THREE_BEARISH_DECLINE" not in new_patterns
            ):
                stats["legacy_only_three_bearish_decline"] += 1
            if (
                "THREE_BEARISH_DECLINE" in new_patterns
                and "THREE_BEARISH_DECLINE" not in old_patterns
            ):
                stats["corrected_only_three_bearish_decline"] += 1
            if str(old_frame.get("bias")) != str(new_frame.get("bias")):
                stats["frame_bias_changed"] += 1
                changed_frame_biases.append(timeframe)

        old_bias = str(legacy.get("bias") or "UNKNOWN").upper()
        new_bias = str(corrected.get("bias") or "UNKNOWN").upper()
        mtf_bias_transitions[f"{old_bias}_TO_{new_bias}"] += 1
        for flag in _MTF_FLAGS:
            if legacy.get(flag) != corrected.get(flag):
                mtf_flag_changes[flag] += 1

        affected = bool(frame_changes)
        analyzed.append({
            "position_id": position_id or None,
            "capture_id": str(capture.get("capture_id") or capture_id or "") or None,
            "symbol": str(outcome.get("symbol") or capture.get("symbol") or "UNKNOWN").upper(),
            "trade_mode": str(outcome.get("trade_mode") or "UNKNOWN").upper(),
            "realized_pnl": _number(outcome.get("realized_pnl")),
            "close_reason": str(outcome.get("close_reason") or "UNKNOWN").upper(),
            "affected": affected,
            "legacy_mtf_bias": old_bias,
            "corrected_mtf_bias": new_bias,
            "legacy_mtf_net": _number(legacy.get("net")),
            "corrected_mtf_net": _number(corrected.get("net")),
            "higher_timeframes_bearish_changed": (
                legacy.get("higher_timeframes_bearish")
                != corrected.get("higher_timeframes_bearish")
            ),
            "weak_countertrend_recovery_changed": (
                legacy.get("weak_countertrend_recovery")
                != corrected.get("weak_countertrend_recovery")
            ),
            "changed_frames": sorted(frame_changes),
            "pattern_changes_by_frame": frame_changes,
            "missing_timeframes": missing,
        })

    affected_rows = [row for row in analyzed if row["affected"]]
    unaffected_rows = [row for row in analyzed if not row["affected"]]
    by_mode: dict[str, Any] = {}
    modes = sorted({str(row.get("trade_mode") or "UNKNOWN") for row in analyzed})
    for mode in modes:
        cohort = [row for row in analyzed if row["trade_mode"] == mode]
        affected_cohort = [row for row in cohort if row["affected"]]
        unaffected_cohort = [row for row in cohort if not row["affected"]]
        by_mode[mode] = {
            "all": _rollup(cohort),
            "affected": _rollup(affected_cohort),
            "unaffected": _rollup(unaffected_cohort),
        }

    worst_affected = sorted(
        affected_rows,
        key=lambda row: (
            row["realized_pnl"] is None,
            row["realized_pnl"] if row["realized_pnl"] is not None else 0.0,
        ),
    )[:20]

    return {
        "schema_version": 1,
        "venue": venue_name,
        "available": bool(analyzed),
        "source": "ENTRY_V2_CAPTURE.closed_candle_windows",
        "comparison": {
            "legacy": "THREE_BULLISH_ADVANCE/THREE_BEARISH_DECLINE used the reversed close-order predicates",
            "corrected": "bullish advance requires rising closes; bearish decline requires falling closes",
            "timeframes": list(_TIMEFRAMES),
            "sample_unit": "unique closed Paper position with an exact entry-capture candle-window match",
        },
        "coverage": {
            "outcome_records_read": len(outcome_rows),
            "unique_outcomes_considered": len(seen_positions),
            "duplicate_or_unidentified_outcomes": duplicate_outcomes,
            "entry_captures_read": len(capture_rows),
            "outcomes_without_exact_capture": unmatched_capture,
            "captures_without_usable_candle_windows": missing_windows,
            "malformed_candle_windows": malformed_windows,
            "analyzed_closed_positions": len(analyzed),
            "full_four_timeframe_replays": full_replays,
            "partial_timeframe_replays": partial_replays,
            "sampled_but_not_replayed": (
                unmatched_capture + missing_windows + malformed_windows
            ),
        },
        "overall": {
            "all": _rollup(analyzed),
            "affected_by_either_predicate": _rollup(affected_rows),
            "unaffected_by_either_predicate": _rollup(unaffected_rows),
            "affected_positions": len(affected_rows),
            "unaffected_positions": len(unaffected_rows),
            "mtf_bias_transitions_legacy_to_corrected": dict(sorted(mtf_bias_transitions.items())),
            "mtf_flag_change_counts": mtf_flag_changes,
        },
        "by_trade_mode": by_mode,
        "by_timeframe": timeframe_totals,
        "worst_affected_positions": [
            {
                "position_id": row["position_id"],
                "capture_id": row["capture_id"],
                "symbol": row["symbol"],
                "trade_mode": row["trade_mode"],
                "net_pnl_after_fees": row["realized_pnl"],
                "close_reason": row["close_reason"],
                "legacy_mtf_bias": row["legacy_mtf_bias"],
                "corrected_mtf_bias": row["corrected_mtf_bias"],
                "legacy_mtf_net": row["legacy_mtf_net"],
                "corrected_mtf_net": row["corrected_mtf_net"],
                "changed_frames": row["changed_frames"],
                "pattern_changes_by_frame": row["pattern_changes_by_frame"],
            }
            for row in worst_affected
        ],
        "interpretation": (
            "This is an association between corrected candle-pattern recognition and the realized outcomes "
            "of trades that were actually executed under the legacy path. It is not a counterfactual replay "
            "of alternate entries, does not prove a trade would have been blocked, and does not estimate "
            "alternate PnL. Only exact captured OHLC windows are analyzed; missing history is excluded."
        ),
        "safety": "READ_ONLY_DIAGNOSTICS_NO_STRATEGY_RISK_EXIT_OR_EXECUTION_CHANGES",
    }


__all__ = ["build_multi_candle_ordering_differential"]
