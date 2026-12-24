#!/usr/bin/env python3
"""Measure compact JSON payload sizes for synthetic opportunity evidence.

This is an offline serialization profile only. It does not connect to a
database, read environment variables, call an exchange, or modify runtime state.
"""
from __future__ import annotations

import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

# Permit direct execution as "python scripts/profile_paper_opportunity_evidence.py".
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.paper_opportunity_shadow import (
    EXPECTED_MARKET_DATA_SOURCE,
    INTERVAL_MS,
    build_due_forward_markouts,
    build_near_threshold_opportunity,
)


BASE_MS = 1_800_000_000_000
SYMBOLS = (
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT",
    "DOGEUSDT", "AVAXUSDT", "TRXUSDT", "LINKUSDT", "DOTUSDT", "LTCUSDT",
    "BCHUSDT", "ATOMUSDT", "NEARUSDT", "ARBUSDT", "OPUSDT", "HBARUSDT",
    "SUIUSDT", "APTUSDT", "ETCUSDT", "XLMUSDT",
)
VENUES = ("MAIN", "BYBIT", "OKX")


def _closed_candles(bar_count: int) -> list[dict[str, Any]]:
    return [
        {
            "open_time": BASE_MS + index * INTERVAL_MS,
            "close_time": BASE_MS + (index + 1) * INTERVAL_MS,
            "is_closed": True,
            "high": 101.0 + index * 0.01,
            "low": 99.0 - index * 0.01,
            "close": 100.0 + index * 0.002,
        }
        for index in range(1, bar_count + 1)
    ]


def build_synthetic_records() -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Build a balanced, representative synthetic profile for every venue."""
    result: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    candles = _closed_candles(48)
    as_of_ms = BASE_MS + 49 * INTERVAL_MS
    reasons = [
        "VOLUME_NOT_CONFIRMING",
        "RSI_PENDING",
        "TREND_ALIGNMENT_MISSING",
        "CORRELATION_FILTER",
        "SPREAD_QUALITY_WARNING",
        "MOMENTUM_NOT_CONFIRMED",
        "MARKET_STRUCTURE_PENDING",
        "HIGHER_TIMEFRAME_CONTEXT",
    ]

    for venue in VENUES:
        for symbol_index, symbol in enumerate(SYMBOLS):
            for mode, threshold in (("SCALP", 65.0), ("SWING", 80.0)):
                # Each symbol/lane contributes a selected sample and one
                # non-selected sample. Non-selected score bands alternate.
                cases = (
                    ("BUY", threshold + 2.25),
                    (
                        "HOLD",
                        threshold - 4.5 if symbol_index % 2 == 0 else threshold + 1.25,
                    ),
                )
                for signal, score in cases:
                    opportunity = build_near_threshold_opportunity(
                        venue=venue,
                        symbol=symbol,
                        trade_mode=mode,
                        signal=signal,
                        score=score,
                        price=100.125,
                        atr=1.234567,
                        captured_at=BASE_MS + INTERVAL_MS + 1_000,
                        decision_5m_candle={
                            "open_time": BASE_MS,
                            "close_time": BASE_MS + INTERVAL_MS,
                            "is_closed": True,
                            "high": 101.0,
                            "low": 99.0,
                            "close": 100.125,
                        },
                        rejection_reasons=reasons,
                        market_data_source=EXPECTED_MARKET_DATA_SOURCE[venue],
                        market_data_transport="EXTERNAL_RELAY",
                    )
                    if opportunity is None:
                        raise RuntimeError(
                            f"synthetic observation rejected: {venue}/{symbol}/{mode}/{signal}"
                        )
                    result[(venue, "observation")].append(opportunity)
                    markouts = build_due_forward_markouts(
                        opportunity,
                        candles,
                        as_of_ms=as_of_ms,
                    )
                    if len(markouts) != 3 or any(row["status"] != "COMPLETE" for row in markouts):
                        raise RuntimeError(
                            f"synthetic markout profile incomplete: {venue}/{symbol}/{mode}/{signal}"
                        )
                    result[(venue, "markout")].extend(markouts)

    return dict(result)


def _json_bytes(record: dict[str, Any]) -> int:
    return len(
        json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    )


def _percentile(values: list[int], percentile: float) -> int:
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(percentile * len(ordered)) - 1))
    return ordered[index]


def profile_records(records: dict[tuple[str, str], list[dict[str, Any]]]) -> dict[str, Any]:
    venues: dict[str, Any] = {}
    for venue in VENUES:
        measurements = {}
        for record_kind in ("observation", "markout"):
            rows = records[(venue, record_kind)]
            sizes = [_json_bytes(row) for row in rows]
            measurements[record_kind] = {
                "record_count": len(rows),
                "total_compact_json_bytes": sum(sizes),
                "mean_compact_json_bytes": round(statistics.fmean(sizes), 2),
                "median_compact_json_bytes": int(statistics.median(sizes)),
                "p95_compact_json_bytes": _percentile(sizes, 0.95),
                "max_compact_json_bytes": max(sizes),
            }
        venues[venue] = measurements

    all_observation_sizes = [
        _json_bytes(row)
        for venue in VENUES
        for row in records[(venue, "observation")]
    ]
    all_markout_sizes = [
        _json_bytes(row)
        for venue in VENUES
        for row in records[(venue, "markout")]
    ]
    mean_observation = statistics.fmean(all_observation_sizes)
    mean_markout = statistics.fmean(all_markout_sizes)

    # These are planning scenarios, not selected production quotas. The first
    # is one observation per symbol/lane/selection-band stratum/day:
    # 22 symbols x 2 lanes x 3 score/selection bands = 132.
    scenarios = []
    for observations_per_day in (132, 792, 3_168, 25_344):
        markouts_per_day = observations_per_day * 3
        bytes_per_day = (
            observations_per_day * mean_observation
            + markouts_per_day * mean_markout
        )
        scenarios.append({
            "observations_per_venue_per_day": observations_per_day,
            "markouts_per_venue_per_day": markouts_per_day,
            "total_rows_per_venue_per_day": observations_per_day + markouts_per_day,
            "estimated_payload_mib_per_venue_per_day": round(bytes_per_day / (1024 ** 2), 4),
            "estimated_payload_mib_per_venue_30_days": round(
                bytes_per_day * 30 / (1024 ** 2), 3
            ),
            "observation_retention_rows_for_30_days": observations_per_day * 30,
            "markout_retention_rows_for_30_days": markouts_per_day * 30,
        })

    return {
        "profile_version": 1,
        "profile_type": "SYNTHETIC_COMPACT_JSON_SERIALIZATION_ONLY",
        "synthetic_venues": list(VENUES),
        "synthetic_symbols_per_venue": len(SYMBOLS),
        "lanes_per_symbol": 2,
        "selection_states_per_lane": 2,
        "observations_profiled_per_venue": len(records[(VENUES[0], "observation")]),
        "markouts_profiled_per_venue": len(records[(VENUES[0], "markout")]),
        "venue_measurements": venues,
        "planning_scenarios": scenarios,
        "storage_interpretation": (
            "Payload-byte arithmetic uses compact UTF-8 JSON serialization. "
            "It is not a measurement of PostgreSQL JSONB pages, tuple/index overhead, "
            "WAL, backups, network traffic, or actual Neon billing. No gzip saving is "
            "assumed because the proposed Postgres stores do not enable whole-record gzip."
        ),
    }


def main() -> None:
    print(json.dumps(profile_records(build_synthetic_records()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
