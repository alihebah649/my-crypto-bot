"""Read-only telemetry for Paper fills and the market quote around them.

These helpers describe the current simulation model. They do not change order
prices, fees, risk, strategy decisions, or exit behavior.
"""
from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any


def _finite_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _bps(value: float | None, reference: float | None) -> float | None:
    if value is None or reference is None or reference <= 0:
        return None
    return round((value / reference - 1.0) * 10_000.0, 6)


def build_market_snapshot(
    *,
    symbol: str,
    last_price: Any,
    bid_price: Any = None,
    ask_price: Any = None,
    market_data_source: str | None = None,
    market_data_transport: str | None = None,
    captured_at: Any = None,
    received_at: Any = None,
    event_time: Any = None,
) -> dict[str, Any]:
    """Build a JSON-safe quote snapshot without inventing missing bid/ask data."""
    last = _finite_number(last_price)
    bid = _finite_number(bid_price)
    ask = _finite_number(ask_price)
    captured = _finite_number(captured_at) or time.time()
    received = _finite_number(received_at)
    spread_bps = None
    spread_percent = None
    midpoint = None
    if bid is not None and ask is not None and bid > 0 and ask > 0 and ask >= bid:
        midpoint = (bid + ask) / 2.0
        if midpoint > 0:
            spread_bps = round((ask - bid) / midpoint * 10_000.0, 6)
        if last is not None and last > 0:
            spread_percent = round((ask - bid) / last * 100.0, 8)
    return {
        "schema_version": 1,
        "symbol": str(symbol or "").strip().upper(),
        "captured_at": captured,
        "market_data_source": str(market_data_source or "UNKNOWN").strip().upper(),
        "market_data_transport": (
            str(market_data_transport).strip().upper()
            if market_data_transport else None
        ),
        "last_price": last,
        "bid_price": bid,
        "ask_price": ask,
        "mid_price": round(midpoint, 12) if midpoint is not None else None,
        "spread_percent": spread_percent,
        "spread_bps": spread_bps,
        "received_at": received,
        "event_time": event_time,
    }


def build_entry_execution_telemetry(
    *,
    market_snapshot: Mapping[str, Any] | None,
    requested_price: Any,
    fill_price: Any,
    quantity: Any,
    commission: Any,
    fee_rate: Any,
) -> dict[str, Any]:
    """Describe a Paper BUY fill relative to the captured Ask/mid/Last quote."""
    snapshot = dict(market_snapshot or {})
    requested = _finite_number(requested_price)
    fill = _finite_number(fill_price)
    qty = _finite_number(quantity)
    fee = _finite_number(commission)
    rate = _finite_number(fee_rate)
    ask = _finite_number(snapshot.get("ask_price"))
    mid = _finite_number(snapshot.get("mid_price"))
    last = _finite_number(snapshot.get("last_price"))
    return {
        "schema_version": 1,
        "execution_model": "PAPER_LAST_PRICE_NO_SLIPPAGE",
        "side": "BUY",
        "requested_price": requested,
        "fill_price": fill,
        "quantity": qty,
        "commission": fee,
        "fee_rate_per_side": rate,
        "slippage_applied": False,
        "reference_price": ask,
        "reference_price_basis": "ASK",
        "fill_vs_reference_bps": _bps(fill, ask),
        "fill_vs_mid_bps": _bps(fill, mid),
        "fill_vs_last_bps": _bps(fill, last),
        "market_snapshot": snapshot,
    }


def build_exit_execution_telemetry(
    *,
    market_snapshot: Mapping[str, Any] | None,
    trigger_price: Any,
    fill_price: Any,
    stop_price: Any = None,
    exit_reason: str | None = None,
    commission: Any = None,
    commission_estimated: Any = None,
    fee_rate: Any = None,
) -> dict[str, Any]:
    """Describe a Paper SELL fill against the observed Bid and stop level."""
    snapshot = dict(market_snapshot or {})
    trigger = _finite_number(trigger_price)
    fill = _finite_number(fill_price)
    stop = _finite_number(stop_price)
    fee = _finite_number(commission)
    rate = _finite_number(fee_rate)
    bid = _finite_number(snapshot.get("bid_price"))
    last = _finite_number(snapshot.get("last_price"))
    return {
        "schema_version": 1,
        "execution_model": "PAPER_DECISION_PRICE_NO_SLIPPAGE",
        "side": "SELL",
        "exit_reason": str(exit_reason or "UNKNOWN").strip().upper(),
        "trigger_price": trigger,
        "fill_price": fill,
        "stop_price": stop,
        "commission": fee,
        "commission_estimated": (
            bool(commission_estimated) if commission_estimated is not None else None
        ),
        "fee_rate_per_side": rate,
        "slippage_applied": False,
        "reference_price": bid,
        "reference_price_basis": "BID",
        "fill_vs_reference_bps": _bps(fill, bid),
        "observed_bid_vs_stop_bps": _bps(bid, stop),
        "observed_last_vs_stop_bps": _bps(last, stop),
        "market_snapshot": snapshot,
    }


__all__ = [
    "build_market_snapshot",
    "build_entry_execution_telemetry",
    "build_exit_execution_telemetry",
]
