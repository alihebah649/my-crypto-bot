#!/usr/bin/env python3
"""Read-only replay of frozen entry candle windows against actual Paper outcomes.

No exchange calls, writes, schema changes, strategy decisions, or order paths.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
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


def build_report(outcomes: list[dict[str, Any]], captures: list[dict[str, Any]]) -> dict[str, Any]:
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
            continue

        coverage[venue]["exact_capture_match"] += 1
        if link_method == "CAPTURE_ID":
            coverage[venue]["exact_capture_id_match"] += 1
        elif link_method == "POSITION_ID":
            coverage[venue]["exact_position_id_match"] += 1

        capture_id = str(capture.get("capture_id") or outcome_capture_id or "").strip()
        windows = _mapping(capture.get("closed_candle_windows"))
        analyzed_frames: dict[str, dict[str, Any]] = {}
        for timeframe in PROJECT_TIMEFRAMES:
            candles = windows.get(timeframe)
            if not isinstance(candles, list) or len(candles) < 8:
                continue
            try:
                analyzed_frames[timeframe] = analyze_multi_candle_context(candles)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue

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
            "bias_by_timeframe": {
                timeframe: str(frame.get("bias") or "UNKNOWN").upper()
                for timeframe, frame in analyzed_frames.items()
            },
        })

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in replay_rows:
        for timeframe, patterns in record["patterns_by_timeframe"].items():
            for pattern in PATTERNS:
                presence = "PRESENT" if pattern in patterns else "ABSENT"
                grouped[
                    f'{record["venue"]}|{record["trade_mode"]}|{timeframe}|{pattern}|{presence}'
                ].append(record)

    pattern_stats = []
    for key, rows in sorted(grouped.items()):
        venue, mode, timeframe, pattern, presence = key.split("|")
        pattern_stats.append({
            "venue": venue, "trade_mode": mode, "timeframe": timeframe,
            "pattern": pattern, "presence": presence, **_rollup(rows),
        })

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
        "schema_version": 3,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source": "Neon paper_evidence; exact capture_id / hosted-lab position_id joins for candle replay",
        "window_days": 30,
        "coverage_by_venue": coverage,
        "actual_outcomes_total": len(actual_rows),
        "analyzed_actual_outcomes": len(replay_rows),
        "outcomes_by_venue": outcomes_by_venue,
        "replayed_outcomes_by_venue": replayed_by_venue,
        "cross_venue_signal_clusters_approx_10m": cross_venue["clusters"],
        "outcomes_in_cross_venue_clusters_approx_10m": cross_venue["outcomes"],
        "cross_venue_cluster_venue_combinations": cross_venue["venue_combinations"],
        "pattern_presence_vs_absence": pattern_stats,
        "replayed_trade_rows": replay_rows,
        "interpretation": (
            "outcomes_by_venue includes every actual Paper outcome in the query window, "
            "whether or not a frozen capture exists. Main outcomes are linked by exact capture_id; "
            "hosted-lab outcomes are linked by exact venue-scoped position_id to the capture row "
            "written when that Paper position opened. Only unique exact links are accepted; ambiguous "
            "links are excluded. Pattern groups include only outcomes with usable frozen windows. "
            "Pattern groups overlap across timeframes and are not independent samples. PAPER_OUTCOME "
            "realized_pnl is actual Paper net PnL after fees. No alternate entry, fill, exit, "
            "or counterfactual PnL is simulated. Cross-venue groups are approximate same-symbol/mode "
            "matches within 10 minutes and require at least two venues."
        ),
        "safety": "READ_ONLY; no exchange calls, database writes, strategy changes, or order execution",
    }


def load_evidence(database_url: str, days: int = 30) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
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
            (list(OUTCOME_TYPES), int(days)),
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

        capture_rows = conn.execute(
            """
            SELECT evidence_type, payload
            FROM paper_evidence
            WHERE recorded_at >= NOW() - (%s * INTERVAL '1 day')
              AND (
                    (evidence_type = 'ENTRY_V2_CAPTURE'
                     AND payload->>'capture_id' = ANY(%s))
                 OR (evidence_type = 'ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB'
                     AND payload->>'position_id' = ANY(%s))
                 OR (evidence_type = 'ENTRY_V2_CAPTURE_OKX_HOSTED_LAB'
                     AND payload->>'position_id' = ANY(%s))
              )
            """,
            (
                int(days),
                sorted(capture_ids["MAIN"]),
                sorted(position_ids["BYBIT"]),
                sorted(position_ids["OKX"]),
            ),
        ).fetchall()

        captures: list[dict[str, Any]] = []
        for row in capture_rows:
            payload = PostgresEvidenceStore._restore_storage_record(dict(row["payload"]))
            payload["_evidence_type"] = row["evidence_type"]
            captures.append(payload)

    return outcomes, captures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.days <= 90:
        parser.error("--days must be between 1 and 90")
    database_url = os.environ.get("NEON_DATABASE_URL") or os.environ.get("PAPER_EVIDENCE_DATABASE_URL")
    if not database_url:
        raise SystemExit("Missing NEON_DATABASE_URL (or PAPER_EVIDENCE_DATABASE_URL) GitHub Actions secret.")
    outcomes, captures = load_evidence(database_url, args.days)
    report = build_report(outcomes, captures)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({
        "actual_outcomes_total": report["actual_outcomes_total"],
        "outcomes_by_venue": report["outcomes_by_venue"],
        "coverage_by_venue": report["coverage_by_venue"],
        "analyzed_actual_outcomes": report["analyzed_actual_outcomes"],
        "cross_venue_signal_clusters_approx_10m": report["cross_venue_signal_clusters_approx_10m"],
        "outcomes_in_cross_venue_clusters_approx_10m": report["outcomes_in_cross_venue_clusters_approx_10m"],
        "output": str(args.output),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
