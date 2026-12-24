#!/usr/bin/env python3
"""Run an offline, isolated Paper lifecycle replay from a JSON archive bundle.

This command performs no network, exchange, Render, Neon or database access.
It uses the real in-memory Paper adapter and Trade Manager runtime only.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.paper_lifecycle_replay import (  # noqa: E402
    ReplayDataError,
    ReplayDecisionSnapshot,
    ReplayMarketConditions,
    HistoricalCandleBook,
    compare_replay_to_actual_paper_outcomes,
    run_historical_paper_replay,
)
from engine.paper_replay_authorizers import (  # noqa: E402
    HostedPaperReplayAuthorizer,
    MainPaperReplayAuthorizer,
)


def _finite(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ReplayDataError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReplayDataError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise ReplayDataError(f"{field} must be a finite number")
    return number


def _timestamp_ms(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ReplayDataError(f"{field} must be a positive integer millisecond timestamp")
    if isinstance(value, int):
        normalized = value
    elif isinstance(value, str) and value.strip().isdigit():
        normalized = int(value.strip())
    else:
        raise ReplayDataError(f"{field} must be a positive integer millisecond timestamp")
    if normalized <= 0:
        raise ReplayDataError(f"{field} must be a positive integer millisecond timestamp")
    return normalized


def _load_bundle(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReplayDataError(f"cannot read replay bundle: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ReplayDataError(
            f"replay bundle is not valid JSON at line {exc.lineno}, column {exc.colno}"
        ) from exc
    if not isinstance(payload, dict):
        raise ReplayDataError("replay bundle root must be a JSON object")
    if type(payload.get("schema_version")) is not int or payload.get("schema_version") != 1:
        raise ReplayDataError("replay bundle schema_version must be integer 1")
    return payload


def _build_book(payload: Mapping[str, Any]) -> HistoricalCandleBook:
    market_history = payload.get("market_history")
    if not isinstance(market_history, Mapping) or not market_history:
        raise ReplayDataError("market_history must contain symbol/timeframe candle arrays")
    return HistoricalCandleBook(market_history)


def _build_decision_snapshots(payload: Mapping[str, Any]) -> list[ReplayDecisionSnapshot]:
    raw_snapshots = payload.get("decision_snapshots")
    if not isinstance(raw_snapshots, list):
        raise ReplayDataError("decision_snapshots must be a JSON array")
    snapshots: list[ReplayDecisionSnapshot] = []
    for index, item in enumerate(raw_snapshots):
        if not isinstance(item, Mapping):
            raise ReplayDataError(f"decision_snapshots[{index}] must be an object")
        required_fields = (
            "symbol",
            "decision_time_ms",
            "snapshot_captured_at_ms",
            "price",
            "bid",
            "ask",
            "quote_volume_usdt",
            "spread_percent",
            "market_data_source",
            "market_breadth_snapshot",
        )
        missing_fields = [
            field for field in required_fields
            if field not in item or item.get(field) is None
        ]
        if missing_fields:
            raise ReplayDataError(
                f"decision_snapshots[{index}] missing required fields: "
                + ",".join(missing_fields)
            )
        source = str(item.get("market_data_source") or "").strip().upper()
        if source == "BINANCE" and not isinstance(item.get("market_data_alignment"), Mapping):
            raise ReplayDataError(
                f"decision_snapshots[{index}] requires market_data_alignment for BINANCE"
            )
        if source in {"BYBIT", "OKX"}:
            receipts = item.get("feed_received_at_ms")
            required_receipts = {
                "ticker", "5m", "15m", "1h", "4h", "btc_ticker", "btc_1h"
            }
            if not isinstance(receipts, Mapping) or not required_receipts.issubset(receipts):
                raise ReplayDataError(
                    f"decision_snapshots[{index}] requires complete {source} feed receipt timestamps"
                )
        if not isinstance(item.get("market_breadth_snapshot"), Mapping):
            raise ReplayDataError(
                f"decision_snapshots[{index}].market_breadth_snapshot must be an object"
            )
        try:
            snapshots.append(ReplayDecisionSnapshot(
                symbol=item.get("symbol"),
                decision_time_ms=item.get("decision_time_ms"),
                snapshot_captured_at_ms=item.get("snapshot_captured_at_ms"),
                price=item.get("price"),
                bid=item.get("bid"),
                ask=item.get("ask"),
                quote_volume_usdt=item.get("quote_volume_usdt"),
                spread_percent=item.get("spread_percent"),
                market_data_source=item.get("market_data_source"),
                feed_received_at_ms=item.get("feed_received_at_ms"),
                market_breadth_snapshot=item.get("market_breadth_snapshot"),
                market_data_alignment=item.get("market_data_alignment"),
                reference_position_id=item.get("reference_position_id"),
            ))
        except (TypeError, ValueError, KeyError) as exc:
            raise ReplayDataError(f"invalid decision_snapshots[{index}]: {exc}") from exc
    return snapshots


def _build_execution_market_conditions(
    payload: Mapping[str, Any],
) -> dict[tuple[str, int], ReplayMarketConditions]:
    rows = payload.get("execution_market_conditions")
    if not isinstance(rows, list):
        raise ReplayDataError("execution_market_conditions must be a JSON array")
    result: dict[tuple[str, int], ReplayMarketConditions] = {}
    for index, item in enumerate(rows):
        if not isinstance(item, Mapping):
            raise ReplayDataError(f"execution_market_conditions[{index}] must be an object")
        symbol = str(item.get("symbol") or "").strip().upper()
        open_time_ms = _timestamp_ms(
            item.get("open_time_ms"),
            f"execution_market_conditions[{index}].open_time_ms",
        )
        key = (symbol, open_time_ms)
        if not symbol or key in result:
            raise ReplayDataError(
                f"invalid or duplicate execution market condition identity: {key}"
            )
        for required_field in ("atr", "quote_volume_usdt", "spread_percent"):
            if required_field not in item or item.get(required_field) is None:
                raise ReplayDataError(
                    f"execution_market_conditions[{index}].{required_field} is required"
                )
        result[key] = ReplayMarketConditions(
            atr=_finite(item.get("atr"), f"execution_market_conditions[{index}].atr"),
            quote_volume_usdt=_finite(
                item.get("quote_volume_usdt"),
                f"execution_market_conditions[{index}].quote_volume_usdt",
            ),
            spread_percent=_finite(
                item.get("spread_percent"),
                f"execution_market_conditions[{index}].spread_percent",
            ),
            ema100=_finite(
                item.get("ema100", 0.0),
                f"execution_market_conditions[{index}].ema100",
            ),
            volatility=_finite(
                item.get("volatility", 0.0),
                f"execution_market_conditions[{index}].volatility",
            ),
        )
    return result


def _build_bar_market_conditions(
    payload: Mapping[str, Any],
) -> dict[tuple[str, int], ReplayMarketConditions]:
    """Load exact market context for each closed-bar lifecycle evaluation."""
    rows = payload.get("bar_market_conditions", [])
    if not isinstance(rows, list):
        raise ReplayDataError("bar_market_conditions must be a JSON array")
    result: dict[tuple[str, int], ReplayMarketConditions] = {}
    for index, item in enumerate(rows):
        if not isinstance(item, Mapping):
            raise ReplayDataError(f"bar_market_conditions[{index}] must be an object")
        symbol = str(item.get("symbol") or "").strip().upper()
        close_time_ms = _timestamp_ms(
            item.get("close_time_ms"),
            f"bar_market_conditions[{index}].close_time_ms",
        )
        key = (symbol, close_time_ms)
        if not symbol or close_time_ms <= 0 or key in result:
            raise ReplayDataError(
                f"invalid or duplicate bar market condition identity: {key}"
            )
        for required_field in ("atr", "quote_volume_usdt", "spread_percent"):
            if required_field not in item or item.get(required_field) is None:
                raise ReplayDataError(
                    f"bar_market_conditions[{index}].{required_field} is required"
                )
        result[key] = ReplayMarketConditions(
            atr=_finite(item.get("atr"), f"bar_market_conditions[{index}].atr"),
            quote_volume_usdt=_finite(
                item.get("quote_volume_usdt"),
                f"bar_market_conditions[{index}].quote_volume_usdt",
            ),
            spread_percent=_finite(
                item.get("spread_percent"),
                f"bar_market_conditions[{index}].spread_percent",
            ),
            ema100=_finite(
                item.get("ema100", 0.0),
                f"bar_market_conditions[{index}].ema100",
            ),
            volatility=_finite(
                item.get("volatility", 0.0),
                f"bar_market_conditions[{index}].volatility",
            ),
        )
    return result


def _build_authorizer(venue: str, fee_rate: float):
    normalized = venue.strip().upper()
    if normalized in {"MAIN", "BINANCE"}:
        return MainPaperReplayAuthorizer(fee_rate=fee_rate)
    if normalized in {"BYBIT", "OKX"}:
        return HostedPaperReplayAuthorizer(normalized, fee_rate=fee_rate)
    raise ReplayDataError("venue must be MAIN, BINANCE, BYBIT or OKX")


def run_bundle(input_path: Path) -> dict[str, Any]:
    payload = _load_bundle(input_path)
    venue = str(payload.get("venue") or "").strip().upper()
    if venue not in {"MAIN", "BINANCE", "BYBIT", "OKX"}:
        raise ReplayDataError("bundle venue must be MAIN, BINANCE, BYBIT or OKX")

    initial_cash = _finite(payload.get("initial_cash", 1000.0), "initial_cash")
    fee_rate = _finite(payload.get("fee_rate", 0.001), "fee_rate")
    slippage_rate = _finite(payload.get("slippage_rate", 0.0005), "slippage_rate")
    if initial_cash <= 0 or not 0 <= fee_rate < 1 or not 0 <= slippage_rate < 1:
        raise ReplayDataError("initial_cash, fee_rate or slippage_rate is outside its valid range")

    book = _build_book(payload)
    snapshots = _build_decision_snapshots(payload)
    execution_conditions = _build_execution_market_conditions(payload)
    bar_conditions = _build_bar_market_conditions(payload)
    authorizer = _build_authorizer(venue, fee_rate)

    report = run_historical_paper_replay(
        book,
        venue=venue,
        decision_snapshots=snapshots,
        execution_market_conditions=execution_conditions,
        entry_authorizer=authorizer,
        bar_market_conditions=bar_conditions,
        initial_cash=initial_cash,
        fee_rate=fee_rate,
        slippage_rate=slippage_rate,
        minimum_history=payload.get("minimum_history"),
    )

    actual_outcomes = payload.get("actual_paper_outcomes")
    if actual_outcomes is not None:
        if not isinstance(actual_outcomes, list):
            raise ReplayDataError("actual_paper_outcomes must be a JSON array")
        report["actual_paper_comparison"] = compare_replay_to_actual_paper_outcomes(
            report,
            actual_outcomes,
        )
    data_warnings: list[str] = []
    if report.get("market_context_carry_forward_count", 0):
        data_warnings.append("BAR_MARKET_CONTEXT_CARRIED_FORWARD")
    if report.get("intrabar_ambiguous_exits", 0):
        data_warnings.append("OHLC_INTRABAR_EXIT_AMBIGUITY")
    if report.get("open_positions", 0):
        data_warnings.append("OPEN_POSITIONS_AT_END_OF_WINDOW")
    if actual_outcomes is None:
        data_warnings.append("NO_ACTUAL_PAPER_OUTCOMES_SUPPLIED")
    parity_blockers = [
        "FULL_DECISION_AND_MARKET_FEED_ARCHIVE_NOT_YET_AVAILABLE",
        "BTC_RECOVERY_EXIT_OVERLAY_NOT_YET_REPLAYED",
        "MAIN_TICKER_CACHE_RECEIPT_TIMELINE_NOT_FULLY_RECONSTRUCTED",
    ]
    if report.get("market_context_carry_forward_count", 0):
        parity_blockers.append("INCOMPLETE_BAR_CLOSE_MARKET_CONTEXT")
    if report.get("intrabar_ambiguous_exits", 0):
        parity_blockers.append("OHLC_INTRABAR_ORDER_AMBIGUITY")
    if report.get("open_positions", 0):
        parity_blockers.append("OPEN_POSITIONS_REMAIN_AT_END_OF_WINDOW")
    if actual_outcomes is None:
        parity_blockers.append("NO_ACTUAL_PAPER_OUTCOME_RECONCILIATION")
    report["replay_data_warnings"] = data_warnings
    report["production_parity_status"] = "NOT_ESTABLISHED"
    report["strategy_conclusion_eligible"] = False
    report["strategy_conclusion_blockers"] = parity_blockers
    report["input_bundle"] = {
        "schema_version": 1,
        "venue": venue,
        "decision_snapshots": len(snapshots),
        "symbols": len(book.symbols()),
        "market_history_timeframes": {
            symbol: list(book.timeframes(symbol)) for symbol in book.symbols()
        },
        "execution_market_conditions": len(execution_conditions),
        "bar_market_conditions": len(bar_conditions),
        "actual_paper_outcomes_supplied": actual_outcomes is not None,
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run isolated, offline Paper lifecycle replay from a JSON archive bundle."
    )
    parser.add_argument("--input", required=True, type=Path, help="Path to replay bundle JSON")
    parser.add_argument("--output", type=Path, help="Output JSON path (default: stdout)")
    args = parser.parse_args()

    try:
        report = run_bundle(args.input)
        rendered = json.dumps(
            report,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered + "\n", encoding="utf-8")
        else:
            print(rendered)
        return 0
    except Exception as exc:
        print(
            f"PAPER_REPLAY_FAILED: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
