#!/usr/bin/env python3
"""Read-only replay of frozen entry candle windows against actual Paper outcomes.

No exchange calls, writes, schema changes, strategy decisions, or order paths.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.postgres_evidence_store import PostgresEvidenceStore
from multi_candle_context import analyze_multi_candle_context

PROJECT_TIMEFRAMES = ("5m", "15m", "1h", "4h")
OUTCOME_TYPES = {
    "PAPER_OUTCOME": "MAIN",
    "PAPER_OUTCOME_BYBIT_HOSTED_LAB": "BYBIT",
    "PAPER_OUTCOME_OKX_HOSTED_LAB": "OKX",
}
CAPTURE_TYPES = {
    "MAIN": "ENTRY_V2_CAPTURE",
    "BYBIT": "ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB",
    "OKX": "ENTRY_V2_CAPTURE_OKX_HOSTED_LAB",
}
VENUES = ("MAIN", "BYBIT", "OKX")

# Pre-registered prospective 7C validation starts after the Neon restoration
# window. This date is a fixed research boundary, not a trading activation date.
PROSPECTIVE_7C_HOLDOUT_START_UTC = "2027-01-02T00:00:00Z"
PROSPECTIVE_7C_HOLDOUT_START_EPOCH = datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp()
PROSPECTIVE_7C_MIN_PRESENT_AND_ABSENT_SAMPLES = 50
PATTERNS = (
    "8C_SELL_OFF_TO_RECOVERY",
    "8C_RALLY_TO_PULLBACK",
    "5C_SELLING_PRESSURE_WEAKENING",
    "FOUR_C_BEAR_TO_BULL_REVERSAL",
    "7C_HIGHER_LOW_STRUCTURE",
    "7C_LOWER_HIGH_STRUCTURE",
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _capture_id(outcome: Mapping[str, Any]) -> str:
    brain = _mapping(outcome.get("brain"))
    entry_v2 = _mapping(outcome.get("entry_v2"))
    authority = _mapping(outcome.get("brain_authority"))
    chain = _mapping(outcome.get("entry_decision_chain"))
    chain_authority = _mapping(chain.get("brain_authority"))
    shadow = _mapping(_mapping(authority.get("context")).get("entry_v2_shadow"))
    return str(
        brain.get("capture_id")
        or entry_v2.get("capture_id")
        or chain_authority.get("capture_id")
        or authority.get("capture_id")
        or shadow.get("capture_id")
        or ""
    ).strip()


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _wilson_interval_95(successes: int, trials: int) -> dict[str, float] | None:
    """Two-sided 95% Wilson score interval for a binomial proportion."""
    if trials <= 0 or successes < 0 or successes > trials:
        return None
    z = 1.959963984540054
    proportion = successes / trials
    z2 = z * z
    denominator = 1.0 + z2 / trials
    center = (proportion + z2 / (2.0 * trials)) / denominator
    margin = (
        z
        * math.sqrt(
            proportion * (1.0 - proportion) / trials
            + z2 / (4.0 * trials * trials)
        )
        / denominator
    )
    return {
        "lower_pct": round(max(0.0, center - margin) * 100.0, 4),
        "upper_pct": round(min(1.0, center + margin) * 100.0, 4),
    }


def _log_choose(n: int, k: int) -> float:
    if k < 0 or k > n:
        return float("-inf")
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def _fisher_exact_two_sided(
    present_wins: int,
    present_losses: int,
    absent_wins: int,
    absent_losses: int,
) -> float | None:
    """Two-sided Fisher exact p-value for decisive W/L counts; flats are excluded."""
    counts = (present_wins, present_losses, absent_wins, absent_losses)
    if any(not isinstance(value, int) or value < 0 for value in counts):
        return None
    total = sum(counts)
    decisive = present_wins + present_losses + absent_wins + absent_losses
    if total == 0 or decisive == 0 or present_wins + present_losses == 0 or absent_wins + absent_losses == 0:
        return None

    row_present = present_wins + present_losses
    column_wins = present_wins + absent_wins
    minimum = max(0, row_present - (total - column_wins))
    maximum = min(row_present, column_wins)
    denominator = _log_choose(total, row_present)
    observed_log_probability = (
        _log_choose(column_wins, present_wins)
        + _log_choose(total - column_wins, row_present - present_wins)
        - denominator
    )
    probabilities = []
    for wins_in_present in range(minimum, maximum + 1):
        log_probability = (
            _log_choose(column_wins, wins_in_present)
            + _log_choose(total - column_wins, row_present - wins_in_present)
            - denominator
        )
        if log_probability <= observed_log_probability + 1e-12:
            probabilities.append(math.exp(log_probability))
    return round(min(1.0, sum(probabilities)), 12)


def _cohort_comparison_statistics(
    present_rows: list[Mapping[str, Any]],
    absent_rows: list[Mapping[str, Any]],
) -> dict[str, Any]:
    def decisive(rows: list[Mapping[str, Any]]) -> tuple[int, int, int]:
        values = [
            value for row in rows
            if (value := _number(row.get("realized_pnl"))) is not None
        ]
        return (
            sum(value > 0 for value in values),
            sum(value < 0 for value in values),
            sum(value == 0 for value in values),
        )

    present_wins, present_losses, present_flats = decisive(present_rows)
    absent_wins, absent_losses, absent_flats = decisive(absent_rows)
    present_n = present_wins + present_losses
    absent_n = absent_wins + absent_losses
    present_values = [
        value for row in present_rows
        if (value := _number(row.get("realized_pnl"))) is not None
    ]
    absent_values = [
        value for row in absent_rows
        if (value := _number(row.get("realized_pnl"))) is not None
    ]
    present_mean = sum(present_values) / len(present_values) if present_values else None
    absent_mean = sum(absent_values) / len(absent_values) if absent_values else None
    return {
        "present_decisive_n": present_n,
        "present_wins": present_wins,
        "present_losses": present_losses,
        "present_flats": present_flats,
        "present_decisive_win_rate_pct": (
            round(100.0 * present_wins / present_n, 4) if present_n else None
        ),
        "present_win_rate_wilson_95": _wilson_interval_95(present_wins, present_n),
        "present_mean_net_pnl_per_position": (
            round(present_mean, 8) if present_mean is not None else None
        ),
        "present_median_net_pnl_per_position": (
            round(float(median(present_values)), 8) if present_values else None
        ),
        "absent_decisive_n": absent_n,
        "absent_wins": absent_wins,
        "absent_losses": absent_losses,
        "absent_flats": absent_flats,
        "absent_decisive_win_rate_pct": (
            round(100.0 * absent_wins / absent_n, 4) if absent_n else None
        ),
        "absent_win_rate_wilson_95": _wilson_interval_95(absent_wins, absent_n),
        "absent_mean_net_pnl_per_position": (
            round(absent_mean, 8) if absent_mean is not None else None
        ),
        "absent_median_net_pnl_per_position": (
            round(float(median(absent_values)), 8) if absent_values else None
        ),
        "mean_net_pnl_difference_present_minus_absent": (
            round(present_mean - absent_mean, 8)
            if present_mean is not None and absent_mean is not None else None
        ),
        "fisher_exact_two_sided_p_exploratory": _fisher_exact_two_sided(
            present_wins, present_losses, absent_wins, absent_losses
        ),
        "test_scope": (
            "Exploratory only: two-sided Fisher exact test on decisive wins/losses; "
            "flat and missing-PnL positions are excluded."
        ),
    }


def _rollup(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    values = [v for row in rows if (v := _number(row.get("realized_pnl"))) is not None]
    wins = sum(v > 0 for v in values)
    losses = sum(v < 0 for v in values)
    gross_wins = sum(v for v in values if v > 0)
    gross_losses = abs(sum(v for v in values if v < 0))
    return {
        "positions": len(rows),
        "with_net_pnl": len(values),
        "wins": wins,
        "losses": losses,
        "flat": len(values) - wins - losses,
        "win_rate_pct": round(100 * wins / len(values), 2) if values else None,
        "net_pnl_after_fees": round(sum(values), 8) if values else None,
        "profit_factor_net": round(gross_wins / gross_losses, 6) if gross_losses else (
            "INF" if gross_wins else None
        ),
    }


def _pattern_presence_rollups(
    rows: list[Mapping[str, Any]],
    *,
    include_source_breakdown: bool = False,
) -> list[dict[str, Any]]:
    """Roll up recorded pattern tags without conflating their evidence sources."""
    grouped: dict[tuple[str, str, str, str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for record in rows:
        frames = _mapping(record.get("patterns_by_timeframe"))
        for timeframe in PROJECT_TIMEFRAMES:
            values = frames.get(timeframe)
            if not isinstance(values, list):
                continue
            present_patterns = {value for value in values if isinstance(value, str)}
            for pattern in PATTERNS:
                presence = "PRESENT" if pattern in present_patterns else "ABSENT"
                key = (
                    str(record.get("venue") or "UNKNOWN").upper(),
                    str(record.get("trade_mode") or "UNKNOWN").upper(),
                    timeframe,
                    pattern,
                    presence,
                )
                grouped[key].append(record)

    output = []
    for key, selected in sorted(grouped.items()):
        venue, mode, timeframe, pattern, presence = key
        item = {
            "venue": venue,
            "trade_mode": mode,
            "timeframe": timeframe,
            "pattern": pattern,
            "presence": presence,
            **_rollup(selected),
        }
        if include_source_breakdown:
            item["source_counts"] = {
                "exact_capture_replay_positions": sum(
                    row.get("pattern_data_source") == "EXACT_CAPTURE_REPLAY"
                    for row in selected
                ),
                "authority_snapshot_only_positions": sum(
                    row.get("pattern_data_source") == "BRAIN_AUTHORITY_COMPACT_SUMMARY"
                    for row in selected
                ),
            }
        output.append(item)
    return output


def _authority_snapshot_index(
    records: list[dict[str, Any]],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Index compact Brain summaries by exact MAIN capture_id; never fuzzy-match."""
    by_venue_capture_id: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        if str(record.get("_evidence_type") or "") != "BRAIN_AUTHORITY":
            continue
        capture_id = str(record.get("capture_id") or "").strip()
        if capture_id:
            by_venue_capture_id[("MAIN", capture_id)].append(record)
    return by_venue_capture_id


def _authority_snapshot_patterns(record: Mapping[str, Any]) -> dict[str, list[str]] | None:
    """Read the four compact pattern arrays; these are not raw candle windows."""
    context = _mapping(record.get("context"))
    shadow = _mapping(context.get("entry_v2_shadow"))
    if not shadow:
        return None
    patterns: dict[str, list[str]] = {}
    for timeframe in PROJECT_TIMEFRAMES:
        values = shadow.get(f"candle_patterns_{timeframe}")
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not value.strip() for value in values
        ):
            return None
        patterns[timeframe] = sorted({value.strip() for value in values})
    return patterns


def _cluster_groups(
    rows: list[Mapping[str, Any]], tolerance_seconds: float = 600.0
) -> list[list[Mapping[str, Any]]]:
    """Group approximate same-symbol/mode entries within 10 minutes of the first row."""
    ordered = sorted(
        (row for row in rows if _number(row.get("opened_at")) is not None),
        key=lambda row: (_number(row.get("opened_at")) or 0.0, str(row.get("symbol") or "")),
    )
    clusters: list[list[Mapping[str, Any]]] = []
    for row in ordered:
        opened = _number(row.get("opened_at"))
        symbol = str(row.get("symbol") or "").upper()
        mode = str(row.get("trade_mode") or "").upper()
        match = None
        for cluster in reversed(clusters):
            first = cluster[0]
            first_opened = _number(first.get("opened_at"))
            if first_opened is None:
                continue
            if opened is not None and opened - first_opened > tolerance_seconds:
                break
            if (
                str(first.get("symbol") or "").upper() == symbol
                and str(first.get("trade_mode") or "").upper() == mode
            ):
                match = cluster
                break
        if match is None:
            clusters.append([row])
        else:
            match.append(row)
    return clusters


def _cross_venue_cluster_summary(
    rows: list[Mapping[str, Any]], tolerance_seconds: float = 600.0
) -> dict[str, Any]:
    """Count only approximate clusters containing at least two distinct venues."""
    cross_venue = [
        group for group in _cluster_groups(rows, tolerance_seconds)
        if len({str(row.get("venue") or "").upper() for row in group}) > 1
    ]
    combinations = Counter(
        "+".join(sorted({str(row.get("venue") or "").upper() for row in group}))
        for group in cross_venue
    )
    return {
        "clusters": len(cross_venue),
        "outcomes": sum(len(group) for group in cross_venue),
        "venue_combinations": dict(sorted(combinations.items())),
    }


def _capture_index(
    captures: list[dict[str, Any]],
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]],
           dict[tuple[str, str], list[dict[str, Any]]]]:
    by_venue_position: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    by_venue_capture_id: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    capture_type_to_venue = {capture_type: venue for venue, capture_type in CAPTURE_TYPES.items()}
    for capture in captures:
        venue = capture_type_to_venue.get(str(capture.get("_evidence_type") or ""))
        if not venue:
            continue
        position_id = str(capture.get("position_id") or "").strip()
        capture_id = str(capture.get("capture_id") or "").strip()
        if position_id:
            by_venue_position[(venue, position_id)].append(capture)
        if capture_id:
            by_venue_capture_id[(venue, capture_id)].append(capture)
    return by_venue_position, by_venue_capture_id


def _find_capture(
    outcome: Mapping[str, Any],
    venue: str,
    by_venue_position: Mapping[tuple[str, str], list[dict[str, Any]]],
    by_venue_capture_id: Mapping[tuple[str, str], list[dict[str, Any]]],
) -> tuple[dict[str, Any] | None, str | None, bool]:
    """Use a unique exact position_id link for hosted labs, capture_id for MAIN."""
    if venue in ("BYBIT", "OKX"):
        position_id = str(outcome.get("position_id") or "").strip()
        matches = by_venue_position.get((venue, position_id), []) if position_id else []
        if len(matches) == 1:
            return matches[0], "POSITION_ID", True
        if len(matches) > 1:
            return None, "AMBIGUOUS_POSITION_ID", False

    capture_id = _capture_id(outcome)
    matches = by_venue_capture_id.get((venue, capture_id), []) if capture_id else []
    if len(matches) == 1:
        return matches[0], "CAPTURE_ID", True
    if len(matches) > 1:
        return None, "AMBIGUOUS_CAPTURE_ID", False
    return None, None, False



def _confirmed_swing_structure(candles: list[dict[str, Any]]) -> dict[str, Any]:
    """Diagnostic-only 7-bar structure from two confirmed local swing points.

    A pivot must be strictly lower/higher than its immediate neighbors. The
    newest bar is never itself a pivot because it has no later closed bar to
    confirm it. Only the last two confirmed pivots are compared.
    """
    empty = {
        "candidate_higher_low": False,
        "candidate_lower_high": False,
        "confirmed_swing_low_count": 0,
        "confirmed_swing_high_count": 0,
    }
    if not isinstance(candles, list) or len(candles) < 7:
        return empty
    try:
        window = candles[-7:]
        lows = [float(row["low"]) for row in window]
        highs = [float(row["high"]) for row in window]
        if any(not math.isfinite(value) for value in lows + highs):
            return empty
        if any(low > high for low, high in zip(lows, highs)):
            return empty
    except (KeyError, TypeError, ValueError, OverflowError):
        return empty

    # Indices 1..5 are the only bars with both a left and right closed bar.
    low_pivots = [
        index for index in range(1, 6)
        if lows[index] < lows[index - 1] and lows[index] < lows[index + 1]
    ]
    high_pivots = [
        index for index in range(1, 6)
        if highs[index] > highs[index - 1] and highs[index] > highs[index + 1]
    ]
    higher_low = (
        len(low_pivots) >= 2
        and lows[low_pivots[-1]] > lows[low_pivots[-2]]
    )
    lower_high = (
        len(high_pivots) >= 2
        and highs[high_pivots[-1]] < highs[high_pivots[-2]]
    )
    return {
        "candidate_higher_low": higher_low,
        "candidate_lower_high": lower_high,
        "confirmed_swing_low_count": len(low_pivots),
        "confirmed_swing_high_count": len(high_pivots),
    }


def _approx_deduplicated_representatives(
    rows: list[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Keep every singleton; choose one venue-priority representative per cross-venue cluster."""
    priority = {"MAIN": 0, "BYBIT": 1, "OKX": 2}
    representatives: list[Mapping[str, Any]] = []
    for group in _cluster_groups(rows):
        venues = {str(row.get("venue") or "").upper() for row in group}
        if len(venues) > 1:
            representatives.append(min(
                group,
                key=lambda row: (
                    priority.get(str(row.get("venue") or "").upper(), 99),
                    _number(row.get("opened_at")) or 0.0,
                ),
            ))
        else:
            representatives.extend(group)
    return representatives


def _seven_candle_structure_diagnostic(
    rows: list[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare legacy labels with confirmed swing-point candidates; never changes scoring."""
    deduplicated = _approx_deduplicated_representatives(rows)
    sample_sets = (
        ("RAW_REPLAYED_OUTCOMES", rows),
        ("APPROX_CROSS_VENUE_DEDUP", deduplicated),
    )
    comparison_groups: dict[tuple[str, str, str, str, str], list[tuple[bool, bool, Mapping[str, Any]]]] = defaultdict(list)
    pnl_groups: dict[tuple[str, str, str, str, str, str, str], list[Mapping[str, Any]]] = defaultdict(list)

    unknown_comparisons: Counter[tuple[str, str, str, str, str]] = Counter()
    unknown_pnl: Counter[tuple[str, str, str, str, str, str]] = Counter()

    for sample_set, selected_rows in sample_sets:
        for record in selected_rows:
            frames = _mapping(record.get("seven_candle_structure_by_timeframe"))
            for timeframe, diagnostic in frames.items():
                if not isinstance(diagnostic, Mapping):
                    continue
                for structure, legacy_key, candidate_key in (
                    ("HIGHER_LOW", "legacy_higher_low", "candidate_higher_low"),
                    ("LOWER_HIGH", "legacy_lower_high", "candidate_lower_high"),
                ):
                    legacy_value = diagnostic.get(legacy_key)
                    candidate_value = diagnostic.get(candidate_key)
                    venues = (str(record.get("venue") or "UNKNOWN").upper(), "ALL")
                    modes = (str(record.get("trade_mode") or "UNKNOWN").upper(), "ALL")
                    for venue in set(venues):
                        for mode in set(modes):
                            group_key = (sample_set, venue, mode, str(timeframe), structure)
                            if isinstance(legacy_value, bool) and isinstance(candidate_value, bool):
                                comparison_groups[group_key].append(
                                    (legacy_value, candidate_value, record)
                                )
                            else:
                                unknown_comparisons[group_key] += 1

                            for detector, value in (
                                ("LEGACY", legacy_value),
                                ("CONFIRMED_SWING_CANDIDATE", candidate_value),
                            ):
                                unknown_key = (
                                    sample_set, venue, mode, str(timeframe), structure, detector
                                )
                                if isinstance(value, bool):
                                    pnl_key = (
                                        sample_set, venue, mode, str(timeframe),
                                        structure, detector, "PRESENT" if value else "ABSENT",
                                    )
                                    pnl_groups[pnl_key].append(record)
                                else:
                                    unknown_pnl[unknown_key] += 1

    comparisons = []
    for key, observations in sorted(comparison_groups.items()):
        sample_set, venue, mode, timeframe, structure = key
        comparisons.append({
            "sample_set": sample_set,
            "venue": venue,
            "trade_mode": mode,
            "timeframe": timeframe,
            "structure": structure,
            "positions": len(observations),
            "legacy_present": sum(legacy for legacy, _candidate, _row in observations),
            "candidate_present": sum(candidate for _legacy, candidate, _row in observations),
            "both_present": sum(legacy and candidate for legacy, candidate, _row in observations),
            "legacy_only": sum(legacy and not candidate for legacy, candidate, _row in observations),
            "candidate_only": sum(candidate and not legacy for legacy, candidate, _row in observations),
            "both_absent": sum(not legacy and not candidate for legacy, candidate, _row in observations),
        })

    pnl_by_presence = []
    for key, group_rows in sorted(pnl_groups.items()):
        sample_set, venue, mode, timeframe, structure, detector, presence = key
        pnl_by_presence.append({
            "sample_set": sample_set,
            "venue": venue,
            "trade_mode": mode,
            "timeframe": timeframe,
            "structure": structure,
            "detector": detector,
            "presence": presence,
            **_rollup(group_rows),
        })

    # Explicit rolling progress for the two cohorts selected for further
    # observation. These are descriptive sample targets, not trade filters.
    target_specs = (
        {
            "target_id": "HIGHER_LOW_5M_SCALP",
            "timeframe": "5m",
            "structure": "HIGHER_LOW",
            "trade_mode": "SCALP",
        },
        {
            "target_id": "HIGHER_LOW_1H_SWING",
            "timeframe": "1h",
            "structure": "HIGHER_LOW",
            "trade_mode": "SWING",
        },
    )
    sample_targets = []
    for spec in target_specs:
        matching_present = []
        matching_absent = []
        excluded_missing_frame_or_candidate = 0
        for record in deduplicated:
            if str(record.get("trade_mode") or "UNKNOWN").upper() != spec["trade_mode"]:
                continue
            frames = _mapping(record.get("seven_candle_structure_by_timeframe"))
            frame = frames.get(spec["timeframe"])
            # A missing/partial timeframe is unknown, not evidence that the
            # candidate structure was absent. Keep it out of both cohorts.
            if (
                not isinstance(frame, Mapping)
                or not isinstance(frame.get("candidate_higher_low"), bool)
            ):
                excluded_missing_frame_or_candidate += 1
                continue
            if frame["candidate_higher_low"]:
                matching_present.append(record)
            else:
                matching_absent.append(record)
        per_venue = {}
        for venue in VENUES:
            venue_present = [
                record for record in matching_present
                if str(record.get("venue") or "UNKNOWN").upper() == venue
            ]
            venue_absent = [
                record for record in matching_absent
                if str(record.get("venue") or "UNKNOWN").upper() == venue
            ]
            venue_rollup = _rollup(venue_present)
            venue_rollup["present"] = venue_rollup.copy()
            venue_rollup["absent"] = _rollup(venue_absent)
            venue_rollup["comparison"] = _cohort_comparison_statistics(
                venue_present, venue_absent
            )
            per_venue[venue] = venue_rollup
        target_size = 50
        current_size = len(matching_present)
        sample_targets.append({
            **spec,
            "sample_set": "APPROX_CROSS_VENUE_DEDUP",
            "sample_count": current_size,
            "observed_absent_count": len(matching_absent),
            "excluded_missing_frame_or_candidate": excluded_missing_frame_or_candidate,
            "target_sample_count": target_size,
            "remaining_to_eligibility": max(0, target_size - current_size),
            "eligible_for_review": current_size >= target_size,
            "actual_pnl_when_present": _rollup(matching_present),
            "actual_pnl_when_absent": _rollup(matching_absent),
            "present_vs_absent_statistics": _cohort_comparison_statistics(
                matching_present, matching_absent
            ),
            "representative_sample_breakdown_by_venue": per_venue,
        })

    # Holm correction is reported only across these two preselected exploratory
    # targets. It does not correct the larger, data-driven pattern search.
    valid_p_values = sorted(
        (
            target["present_vs_absent_statistics"]["fisher_exact_two_sided_p_exploratory"],
            index,
        )
        for index, target in enumerate(sample_targets)
        if target["present_vs_absent_statistics"]["fisher_exact_two_sided_p_exploratory"] is not None
    )
    running_adjusted = 0.0
    valid_count = len(valid_p_values)
    for rank, (p_value, target_index) in enumerate(valid_p_values):
        adjusted = min(1.0, (valid_count - rank) * p_value)
        running_adjusted = max(running_adjusted, adjusted)
        sample_targets[target_index]["present_vs_absent_statistics"][
            "holm_adjusted_p_value_across_selected_targets_exploratory"
        ] = round(running_adjusted, 12)

    return {
        "method": (
            "Candidate = last two strictly confirmed 3-bar swing lows/highs in each chronological "
            "7-candle window; a pivot needs one closed candle on each side, so the newest candle "
            "cannot be a pivot. Legacy flags are copied from the existing analyzer. "
            "No candidate output is fed into bias, score, entry, or execution."
        ),
        "sample_sizes": {
            "raw_replayed_outcomes": len(rows),
            "approx_cross_venue_deduplicated_representatives": len(deduplicated),
            "deduplication_note": (
                "Approximate only: collapse a same-symbol/mode cluster within 10 minutes only "
                "when more than one venue is present; choose MAIN, then BYBIT, then OKX. "
                "Singleton and same-venue-only groups remain intact."
            ),
        },
        "legacy_vs_candidate": comparisons,
        "actual_pnl_by_presence": pnl_by_presence,
        "unknown_coverage": [
            {
                "sample_set": key[0],
                "venue": key[1],
                "trade_mode": key[2],
                "timeframe": key[3],
                "structure": key[4],
                "detector": "PAIR_COMPARISON",
                "unknown_positions": count,
            }
            for key, count in sorted(unknown_comparisons.items())
        ] + [
            {
                "sample_set": key[0],
                "venue": key[1],
                "trade_mode": key[2],
                "timeframe": key[3],
                "structure": key[4],
                "detector": key[5],
                "unknown_positions": count,
            }
            for key, count in sorted(unknown_pnl.items())
        ],
        "sample_targets": sample_targets,
    }

def _prospective_7c_holdout_diagnostic(
    rows: list[Mapping[str, Any]],
    cutoff_epoch: float = PROSPECTIVE_7C_HOLDOUT_START_EPOCH,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Evaluate pre-registered 7C hypotheses on a strictly later outcome cohort.

    Samples remain venue-isolated. This is an observational test of positions
    actually opened by the existing Paper bot, not a counterfactual test of
    rejected entry opportunities and not a production-rule approval.
    """
    if not math.isfinite(cutoff_epoch):
        raise ValueError("cutoff_epoch must be finite")
    current_epoch = (
        datetime.now(timezone.utc).timestamp()
        if now_epoch is None else float(now_epoch)
    )
    if not math.isfinite(current_epoch):
        raise ValueError("now_epoch must be finite")

    target_specs = (
        {
            "target_id": "HIGHER_LOW_5M_SCALP",
            "timeframe": "5m",
            "trade_mode": "SCALP",
        },
        {
            "target_id": "HIGHER_LOW_1H_SWING",
            "timeframe": "1h",
            "trade_mode": "SWING",
        },
    )
    output_targets = []
    any_holdout_samples = False
    any_review_eligible = False

    for spec in target_specs:
        venue_reports = {}
        for venue in VENUES:
            buckets: dict[str, dict[str, Any]] = {
                "DEVELOPMENT_BEFORE_CUTOFF": {
                    "present": [],
                    "absent": [],
                    "unknown_pattern": 0,
                    "missing_pnl": 0,
                    "missing_open_timestamp": 0,
                },
                "PROSPECTIVE_HOLDOUT": {
                    "present": [],
                    "absent": [],
                    "unknown_pattern": 0,
                    "missing_pnl": 0,
                    "missing_open_timestamp": 0,
                },
            }

            for record in rows:
                if str(record.get("venue") or "UNKNOWN").upper() != venue:
                    continue
                if str(record.get("trade_mode") or "UNKNOWN").upper() != spec["trade_mode"]:
                    continue

                opened_at = _number(record.get("opened_at"))
                if opened_at is None:
                    # Cannot assign an outcome to either chronological period.
                    buckets["PROSPECTIVE_HOLDOUT"]["missing_open_timestamp"] += 1
                    continue

                period = (
                    "PROSPECTIVE_HOLDOUT"
                    if opened_at >= cutoff_epoch
                    else "DEVELOPMENT_BEFORE_CUTOFF"
                )
                if period == "PROSPECTIVE_HOLDOUT":
                    any_holdout_samples = True
                bucket = buckets[period]
                frames = _mapping(record.get("seven_candle_structure_by_timeframe"))
                frame = frames.get(spec["timeframe"])
                if not isinstance(frame, Mapping) or not isinstance(
                    frame.get("candidate_higher_low"), bool
                ):
                    bucket["unknown_pattern"] += 1
                    continue

                pnl = _number(record.get("realized_pnl"))
                if pnl is None:
                    bucket["missing_pnl"] += 1
                    continue

                bucket[
                    "present" if frame["candidate_higher_low"] else "absent"
                ].append(record)

            period_reports = {}
            for period_name, bucket in buckets.items():
                present = bucket["present"]
                absent = bucket["absent"]
                stats = _cohort_comparison_statistics(present, absent)
                eligible = (
                    period_name == "PROSPECTIVE_HOLDOUT"
                    and current_epoch >= cutoff_epoch
                    and len(present) >= PROSPECTIVE_7C_MIN_PRESENT_AND_ABSENT_SAMPLES
                    and len(absent) >= PROSPECTIVE_7C_MIN_PRESENT_AND_ABSENT_SAMPLES
                )
                any_review_eligible = any_review_eligible or eligible
                period_reports[period_name] = {
                    "candidate_present": _rollup(present),
                    "candidate_absent": _rollup(absent),
                    "present_vs_absent_statistics": stats,
                    "unknown_pattern_rows": bucket["unknown_pattern"],
                    "missing_pnl_rows": bucket["missing_pnl"],
                    "missing_open_timestamp_rows": bucket["missing_open_timestamp"],
                    "minimum_present_and_absent_samples_for_review": (
                        PROSPECTIVE_7C_MIN_PRESENT_AND_ABSENT_SAMPLES
                    ),
                    "eligible_for_review": eligible,
                }
            venue_reports[venue] = period_reports

        output_targets.append({
            **spec,
            "venue_results": venue_reports,
        })

    if current_epoch < cutoff_epoch:
        status = "NOT_STARTED_CUTOFF_IN_FUTURE"
    elif any_review_eligible:
        status = "REVIEW_ELIGIBLE_AT_LEAST_ONE_VENUE"
    elif any_holdout_samples:
        status = "COLLECTING_POST_CUTOFF_OUTCOMES"
    else:
        status = "AWAITING_POST_CUTOFF_CLOSED_OUTCOMES"

    return {
        "status": status,
        "cutoff_utc": PROSPECTIVE_7C_HOLDOUT_START_UTC,
        "cutoff_epoch": cutoff_epoch,
        "sample_policy": (
            "Each venue is analyzed independently. Review eligibility requires at least "
            f"{PROSPECTIVE_7C_MIN_PRESENT_AND_ABSENT_SAMPLES} valid-PnL positions with the "
            "candidate present and the same number with it absent, in the prospective period. "
            "Eligibility is for manual review only, never production approval."
        ),
        "limitations": (
            "This uses only actually opened Paper positions with exact frozen entry captures and "
            "closed outcomes. It cannot measure rejected/unselected opportunities or establish that "
            "adding the pattern would improve entry selection. Venue cohorts are not pooled and "
            "no approximate cross-venue deduplication is used."
        ),
        "hypotheses": output_targets,
    }


def build_report(
    outcomes: list[dict[str, Any]],
    captures: list[dict[str, Any]],
    window_days: int = 30,
    authority_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    actual_rows: list[dict[str, Any]] = []
    replay_rows: list[dict[str, Any]] = []
    coverage: dict[str, dict[str, int]] = {
        venue: {
            "outcomes": 0,
            "outcome_capture_id_present": 0,
            "exact_capture_id_match": 0,
            "exact_position_id_match": 0,
            "exact_capture_match": 0,
            "full_four_frame_replay": 0,
            "partial_replay": 0,
            "unmatched": 0,
            "ambiguous_capture_link": 0,
            "malformed_or_missing_windows": 0,
        }
        for venue in VENUES
    }
    by_venue_position, by_venue_capture_id = _capture_index(captures)
    authority_by_venue_capture_id = _authority_snapshot_index(authority_records or [])
    authority_snapshot_rows: list[dict[str, Any]] = []
    authority_fallback_coverage: dict[str, dict[str, int]] = {
        venue: {
            "unmatched_outcomes_considered": 0,
            "unique_authority_snapshot_links": 0,
            "usable_four_frame_pattern_summaries": 0,
            "ambiguous_authority_snapshot_links": 0,
            "missing_or_invalid_authority_snapshots": 0,
            "pattern_frames_available": 0,
        }
        for venue in VENUES
    }
    authority_parity = {
        "matched_capture_rows_with_unique_authority_snapshot": 0,
        "frames_compared": 0,
        "frames_matching": 0,
        "frames_mismatching": 0,
        "missing_authority_snapshots": 0,
        "ambiguous_authority_snapshots": 0,
        "invalid_authority_snapshots": 0,
    }

    for source in outcomes:
        venue = OUTCOME_TYPES.get(str(source.get("_evidence_type") or ""))
        if not venue:
            continue

        coverage[venue]["outcomes"] += 1
        outcome_capture_id = _capture_id(source)
        if outcome_capture_id:
            coverage[venue]["outcome_capture_id_present"] += 1

        actual = {
            "venue": venue,
            "position_id": str(source.get("position_id") or ""),
            "capture_id": outcome_capture_id or None,
            "symbol": str(source.get("symbol") or "UNKNOWN").upper(),
            "trade_mode": str(source.get("trade_mode") or "UNKNOWN").upper(),
            "opened_at": _number(source.get("opened_at")),
            "realized_pnl": _number(source.get("realized_pnl")),
            "close_reason": str(source.get("close_reason") or "UNKNOWN").upper(),
        }
        actual_rows.append(actual)

        capture, link_method, exact_link = _find_capture(
            source, venue, by_venue_position, by_venue_capture_id
        )
        if not exact_link or capture is None:
            if link_method and link_method.startswith("AMBIGUOUS_"):
                coverage[venue]["ambiguous_capture_link"] += 1
            else:
                coverage[venue]["unmatched"] += 1
                if venue == "MAIN":
                    fallback = authority_fallback_coverage[venue]
                    fallback["unmatched_outcomes_considered"] += 1
                    authority_matches = (
                        authority_by_venue_capture_id.get(("MAIN", outcome_capture_id), [])
                        if outcome_capture_id else []
                    )
                    if len(authority_matches) > 1:
                        fallback["ambiguous_authority_snapshot_links"] += 1
                    elif len(authority_matches) == 1:
                        fallback["unique_authority_snapshot_links"] += 1
                        snapshot_patterns = _authority_snapshot_patterns(authority_matches[0])
                        if snapshot_patterns is None:
                            fallback["missing_or_invalid_authority_snapshots"] += 1
                        else:
                            fallback["usable_four_frame_pattern_summaries"] += 1
                            fallback["pattern_frames_available"] += len(snapshot_patterns)
                            authority_snapshot_rows.append({
                                **actual,
                                "patterns_by_timeframe": snapshot_patterns,
                                "pattern_data_source": "BRAIN_AUTHORITY_COMPACT_SUMMARY",
                            })
                    else:
                        fallback["missing_or_invalid_authority_snapshots"] += 1
            continue

        coverage[venue]["exact_capture_match"] += 1
        if link_method == "CAPTURE_ID":
            coverage[venue]["exact_capture_id_match"] += 1
        elif link_method == "POSITION_ID":
            coverage[venue]["exact_position_id_match"] += 1

        capture_id = str(capture.get("capture_id") or outcome_capture_id or "").strip()
        windows = _mapping(capture.get("closed_candle_windows"))
        analyzed_frames: dict[str, dict[str, Any]] = {}
        structure_diagnostics: dict[str, dict[str, Any]] = {}
        for timeframe in PROJECT_TIMEFRAMES:
            candles = windows.get(timeframe)
            if not isinstance(candles, list) or len(candles) < 8:
                continue
            try:
                analyzed_frame = analyze_multi_candle_context(candles)
                analyzed_frames[timeframe] = analyzed_frame
                legacy_patterns = set(analyzed_frame.get("patterns") or [])
                candidate = _confirmed_swing_structure(candles[-7:])
                structure_diagnostics[timeframe] = {
                    "legacy_higher_low": "7C_HIGHER_LOW_STRUCTURE" in legacy_patterns,
                    "legacy_lower_high": "7C_LOWER_HIGH_STRUCTURE" in legacy_patterns,
                    **candidate,
                }
            except (KeyError, TypeError, ValueError, OverflowError):
                continue

        if venue == "MAIN":
            authority_matches = authority_by_venue_capture_id.get(("MAIN", outcome_capture_id), [])
            if len(authority_matches) > 1:
                authority_parity["ambiguous_authority_snapshots"] += 1
            elif len(authority_matches) == 1:
                authority_patterns = _authority_snapshot_patterns(authority_matches[0])
                if authority_patterns is None:
                    authority_parity["invalid_authority_snapshots"] += 1
                else:
                    authority_parity["matched_capture_rows_with_unique_authority_snapshot"] += 1
                    for timeframe, analyzed_frame in analyzed_frames.items():
                        authority_parity["frames_compared"] += 1
                        replay_patterns = sorted({
                            value for value in (analyzed_frame.get("patterns") or [])
                            if isinstance(value, str)
                        })
                        if authority_patterns.get(timeframe) == replay_patterns:
                            authority_parity["frames_matching"] += 1
                        else:
                            authority_parity["frames_mismatching"] += 1
            else:
                authority_parity["missing_authority_snapshots"] += 1

        if len(analyzed_frames) == 4:
            coverage[venue]["full_four_frame_replay"] += 1
        elif analyzed_frames:
            coverage[venue]["partial_replay"] += 1
        else:
            coverage[venue]["malformed_or_missing_windows"] += 1
            continue

        replay_rows.append({
            **actual,
            "capture_id": capture_id or None,
            "capture_link_method": link_method,
            "patterns_by_timeframe": {
                timeframe: sorted(set(frame.get("patterns") or []))
                for timeframe, frame in analyzed_frames.items()
            },
            "pattern_data_source": "EXACT_CAPTURE_REPLAY",
            "bias_by_timeframe": {
                timeframe: str(frame.get("bias") or "UNKNOWN").upper()
                for timeframe, frame in analyzed_frames.items()
            },
            "seven_candle_structure_by_timeframe": structure_diagnostics,
        })

    pattern_stats = _pattern_presence_rollups(replay_rows)
    authority_snapshot_pattern_stats = _pattern_presence_rollups(authority_snapshot_rows)
    combined_pattern_stats = _pattern_presence_rollups(
        replay_rows + authority_snapshot_rows,
        include_source_breakdown=True,
    )

    outcomes_by_venue = {
        venue: _rollup([row for row in actual_rows if row["venue"] == venue])
        for venue in VENUES
    }
    replayed_by_venue = {
        venue: _rollup([row for row in replay_rows if row["venue"] == venue])
        for venue in VENUES
    }
    cross_venue = _cross_venue_cluster_summary(actual_rows)

    return {
        "schema_version": 6,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source": "Three dedicated per-venue Render Postgres databases; exact capture_id / hosted-lab position_id joins for candle replay",
        "source_by_venue": {venue: "RENDER_POSTGRES" for venue in VENUES},
        "window_days": window_days,
        "coverage_by_venue": coverage,
        "actual_outcomes_total": len(actual_rows),
        "analyzed_actual_outcomes": len(replay_rows),
        "outcomes_by_venue": outcomes_by_venue,
        "replayed_outcomes_by_venue": replayed_by_venue,
        "cross_venue_signal_clusters_approx_10m": cross_venue["clusters"],
        "outcomes_in_cross_venue_clusters_approx_10m": cross_venue["outcomes"],
        "cross_venue_cluster_venue_combinations": cross_venue["venue_combinations"],
        "pattern_presence_vs_absence": pattern_stats,
        "pattern_presence_vs_absence_authority_snapshot_only": authority_snapshot_pattern_stats,
        "pattern_presence_vs_absence_with_authority_snapshot_fallback": combined_pattern_stats,
        "authority_snapshot_fallback_coverage": authority_fallback_coverage,
        "authority_snapshot_parity_validation": authority_parity,
        "seven_candle_structure_window_coverage": {
            "raw_candle_replay_positions": len(replay_rows),
            "authority_summary_only_positions": len(authority_snapshot_rows),
            "authority_summary_only_excluded_from_confirmed_swing_candidate": len(authority_snapshot_rows),
            "candidate_structure_source": "closed_candle_windows only",
        },
        "seven_candle_structure_diagnostic": _seven_candle_structure_diagnostic(replay_rows),
        "prospective_7c_validation": _prospective_7c_holdout_diagnostic(replay_rows),
        "replayed_trade_rows": replay_rows,
        "interpretation": (
            "outcomes_by_venue includes every actual Paper outcome in the query window, "
            "whether or not a frozen capture exists. Main raw candle replays use exact capture_id; "
            "hosted-lab replays use exact venue-scoped position_id. The authority-snapshot fallback "
            "uses only a unique exact capture_id link to BRAIN_AUTHORITY compact pattern arrays. "
            "Those arrays are validated against the raw replay for overlapping MAIN captures, but "
            "they do not contain raw OHLC windows and are not used by the confirmed 7C swing detector "
            "or prospective holdout. pattern_presence_vs_absence is raw-replay-only; the separate "
            "with-authority-fallback field adds summary-only MAIN rows. Pattern groups overlap across "
            "timeframes and are not independent samples. PAPER_OUTCOME realized_pnl is actual Paper "
            "net PnL after fees. No alternate entry, fill, exit, or counterfactual PnL is simulated. "
            "Cross-venue groups are approximate same-symbol/mode matches within 10 minutes and require "
            "at least two venues."
        ),
        "safety": "READ_ONLY; no exchange calls, database writes, strategy changes, or order execution",
    }


def load_evidence(
    database_url: str,
    days: int = 30,
    *,
    venues: tuple[str, ...] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read one database, optionally restricting it to explicit venue evidence."""
    selected_venues = tuple(
        str(venue).strip().upper() for venue in (venues or VENUES)
    )
    if (
        not selected_venues
        or len(set(selected_venues)) != len(selected_venues)
        or any(venue not in VENUES for venue in selected_venues)
    ):
        raise ValueError("venues must contain unique supported venue names")

    selected_outcome_types = [
        evidence_type
        for evidence_type, venue in OUTCOME_TYPES.items()
        if venue in selected_venues
    ]
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise RuntimeError("psycopg is required; install requirements.txt") from exc

    with psycopg.connect(database_url, connect_timeout=10, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute(
            """
            SELECT evidence_type, payload
            FROM paper_evidence
            WHERE evidence_type = ANY(%s)
              AND recorded_at >= NOW() - (%s * INTERVAL '1 day')
            ORDER BY recorded_at
            """,
            (selected_outcome_types, int(days)),
        ).fetchall()

        outcomes: list[dict[str, Any]] = []
        capture_ids: dict[str, set[str]] = {venue: set() for venue in VENUES}
        position_ids: dict[str, set[str]] = {venue: set() for venue in VENUES}
        for row in rows:
            payload = PostgresEvidenceStore._restore_storage_record(dict(row["payload"]))
            evidence_type = str(row["evidence_type"])
            payload["_evidence_type"] = evidence_type
            outcomes.append(payload)
            venue = OUTCOME_TYPES.get(evidence_type)
            if not venue:
                continue
            capture_id = _capture_id(payload)
            if capture_id:
                capture_ids[venue].add(capture_id)
            position_id = str(payload.get("position_id") or "").strip()
            if position_id and venue in ("BYBIT", "OKX"):
                position_ids[venue].add(position_id)

        capture_clauses: list[str] = []
        capture_params: list[list[str]] = []
        if "MAIN" in selected_venues:
            capture_clauses.append(
                "(evidence_type = 'ENTRY_V2_CAPTURE' "
                "AND payload->>'capture_id' = ANY(%s))"
            )
            capture_params.append(sorted(capture_ids["MAIN"]))
        if "BYBIT" in selected_venues:
            capture_clauses.append(
                "(evidence_type = 'ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB' "
                "AND payload->>'position_id' = ANY(%s))"
            )
            capture_params.append(sorted(position_ids["BYBIT"]))
        if "OKX" in selected_venues:
            capture_clauses.append(
                "(evidence_type = 'ENTRY_V2_CAPTURE_OKX_HOSTED_LAB' "
                "AND payload->>'position_id' = ANY(%s))"
            )
            capture_params.append(sorted(position_ids["OKX"]))

        captures: list[dict[str, Any]] = []
        if capture_clauses:
            capture_rows = conn.execute(
                """
                SELECT evidence_type, payload
                FROM paper_evidence
                WHERE """ + " OR ".join(capture_clauses),
                tuple(capture_params),
            ).fetchall()
            for row in capture_rows:
                payload = PostgresEvidenceStore._restore_storage_record(dict(row["payload"]))
                payload["_evidence_type"] = row["evidence_type"]
                captures.append(payload)

        authority_records: list[dict[str, Any]] = []
        if "MAIN" in selected_venues:
            authority_rows = conn.execute(
                """
                SELECT evidence_type, payload
                FROM paper_evidence
                WHERE evidence_type = 'BRAIN_AUTHORITY'
                  AND payload->>'capture_id' = ANY(%s)
                """,
                (sorted(capture_ids["MAIN"]),),
            ).fetchall()

            for row in authority_rows:
                payload = PostgresEvidenceStore._restore_storage_record(dict(row["payload"]))
                payload["_evidence_type"] = row["evidence_type"]
                authority_records.append(payload)

    return outcomes, captures, authority_records


def load_evidence_from_sources(
    database_urls: Mapping[str, str],
    days: int = 30,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read MAIN, BYBIT and OKX from their own Render DBs; never use a fallback DB."""
    normalized = {
        str(venue).strip().upper(): str(url or "").strip()
        for venue, url in database_urls.items()
    }
    if set(normalized) != set(VENUES):
        raise ValueError("database_urls must provide exactly MAIN, BYBIT and OKX")
    missing = [venue for venue in VENUES if not normalized[venue]]
    if missing:
        raise ValueError("Missing Render database URL for: " + ", ".join(missing))

    combined_outcomes: list[dict[str, Any]] = []
    combined_captures: list[dict[str, Any]] = []
    combined_authority: list[dict[str, Any]] = []
    for venue in VENUES:
        outcomes, captures, authority = load_evidence(
            normalized[venue],
            days,
            venues=(venue,),
        )
        combined_outcomes.extend(outcomes)
        combined_captures.extend(captures)
        combined_authority.extend(authority)
    return combined_outcomes, combined_captures, combined_authority


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--allow-external-render-db-egress",
        action="store_true",
        help=(
            "Explicitly permit downloading raw Paper evidence and frozen candle "
            "captures from the three external Render Postgres databases. This "
            "uses Render outbound bandwidth; do not use for routine reporting."
        ),
    )
    args = parser.parse_args()
    if not 1 <= args.days <= 90:
        parser.error("--days must be between 1 and 90")
    if not args.allow_external_render_db_egress:
        raise SystemExit(
            "Refusing external Render database reads: raw evidence/candle captures "
            "can consume substantial outbound bandwidth. Use the per-service "
            "internal aggregation path instead, or pass "
            "--allow-external-render-db-egress only for an explicitly approved run."
        )

    database_urls = {
        venue: os.environ.get(f"PAPER_{venue}_RENDER_DATABASE_URL", "")
        for venue in VENUES
    }
    missing = [
        f"PAPER_{venue}_RENDER_DATABASE_URL"
        for venue in VENUES
        if not database_urls[venue]
    ]
    if missing:
        raise SystemExit(
            "Missing required GitHub Actions secrets: " + ", ".join(missing)
        )

    outcomes, captures, authority_records = load_evidence_from_sources(
        database_urls, args.days
    )
    report = build_report(
        outcomes,
        captures,
        window_days=args.days,
        authority_records=authority_records,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({
        "actual_outcomes_total": report["actual_outcomes_total"],
        "outcomes_by_venue": report["outcomes_by_venue"],
        "coverage_by_venue": report["coverage_by_venue"],
        "analyzed_actual_outcomes": report["analyzed_actual_outcomes"],
        "main_authority_pattern_fallback": report["authority_snapshot_fallback_coverage"]["MAIN"],
        "authority_snapshot_parity_validation": report["authority_snapshot_parity_validation"],
        "cross_venue_signal_clusters_approx_10m": report["cross_venue_signal_clusters_approx_10m"],
        "outcomes_in_cross_venue_clusters_approx_10m": report["outcomes_in_cross_venue_clusters_approx_10m"],
        "output": str(args.output),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
