"""Offline adapter that drives the real Paper-only Trade Manager lifecycle.

This harness accepts already-approved entry candidates. It reuses the repository's
actual Part-6 risk gateway, Part-8 exit policy/controller, and PaperExecutionAdapter.
It does not execute production scoring/Brain profiles and must not be described as
a full MAIN/hosted entry-pipeline replay until those profile adapters are added.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Mapping

from core.paper_execution_adapter import PaperExecutionAdapter
from trade_manager.calculator import PositionCalculator
from trade_manager.correlation_provider import KlineCorrelationProvider
from trade_manager.models import Position
from trade_manager.part6_risk import RiskConfig
from trade_manager.repository import PositionRepository
from trade_manager.shadow_integration import ShadowTradeManagerRuntime

from .paper_lifecycle_replay import (
    HistoricalCandleBook,
    ReplayCandle,
    ReplayClock,
    ReplayExecutionModel,
)


@dataclass(frozen=True, slots=True)
class LifecycleFillRecord:
    position_id: str
    venue: str
    symbol: str
    trade_mode: str
    side: str
    phase: str
    reference_price: float
    fill_price: float
    quantity: float
    fee: float
    spread_percent: float
    slippage_percent: float
    client_order_id: str | None = None
    gap_through_stop: bool = False


def _normalized_symbol(value: Any) -> str:
    symbol = str(value or "").strip().upper()
    if not symbol:
        raise ValueError("symbol must not be empty")
    return symbol


def _market_context(
    *,
    atr: float,
    volume_usdt: float,
    spread_percent: float,
    ema100: float,
    volatility: float = 0.0,
) -> dict[str, float]:
    values = {
        "atr": atr,
        "volume_usdt": volume_usdt,
        "spread_percent": spread_percent,
        "ema100": ema100,
        "volatility": volatility,
    }
    normalized: dict[str, float] = {}
    for key, raw in values.items():
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{key} must be finite") from exc
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{key} must be finite and non-negative")
        normalized[key] = value
    if normalized["spread_percent"] >= 200:
        raise ValueError("spread_percent must be below 200")
    return normalized


class PaperTradeManagerReplay:
    """Run real Trade Manager positions against deterministic historical marks.

    Usage must be enclosed in ReplayClock.activate(). Entries are passed in
    only after an external profile gate has approved them. The harness does not
    call public APIs, exchange endpoints, Telegram, Render, Neon or Postgres.
    """

    def __init__(
        self,
        *,
        candle_book: HistoricalCandleBook,
        clock: ReplayClock,
        initial_cash: float = 1000.0,
        fee_rate: float = 0.001,
        execution_model: ReplayExecutionModel | None = None,
        risk_config: RiskConfig | None = None,
        venue: str = "MAIN",
    ) -> None:
        if not isinstance(candle_book, HistoricalCandleBook):
            raise TypeError("candle_book must be HistoricalCandleBook")
        if not isinstance(clock, ReplayClock) or not clock._active:
            raise RuntimeError("activate ReplayClock before constructing PaperTradeManagerReplay")
        try:
            cash = float(initial_cash)
            fee = float(fee_rate)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("initial_cash and fee_rate must be finite") from exc
        if not math.isfinite(cash) or cash <= 0:
            raise ValueError("initial_cash must be finite and positive")
        if not math.isfinite(fee) or not 0 <= fee < 1:
            raise ValueError("fee_rate must be finite and in [0, 1)")

        normalized_venue = str(venue or "").strip().upper()
        if normalized_venue not in {"MAIN", "BYBIT", "OKX"}:
            raise ValueError("venue must be MAIN, BYBIT or OKX")
        self.venue = normalized_venue
        self.candle_book = candle_book
        self.clock = clock
        self.execution_model = execution_model or ReplayExecutionModel(
            fee_rate=fee,
            slippage_rate=0.0005,
        )
        if not math.isclose(self.execution_model.fee_rate, fee, rel_tol=0.0, abs_tol=1e-15):
            raise ValueError("execution model fee_rate must match the Paper adapter fee_rate")

        self.repository = PositionRepository()
        self.adapter = PaperExecutionAdapter(initial_cash=cash, fee_rate=fee)
        self._market_contexts: dict[str, dict[str, float]] = {}
        self._bar_contexts: dict[str, dict[str, Any]] = {}
        self._fill_records: list[LifecycleFillRecord] = []
        self._watchdog_results: list[dict[str, Any]] = []
        self._entry_attempts = 0
        self._entry_filled = 0
        self._entry_rejected = 0
        self._entry_rejections: list[dict[str, Any]] = []

        def candle_loader(symbol: str):
            return [
                {
                    "open_time": candle.open_time_ms,
                    "close_time": candle.close_time_ms,
                    "close": candle.close,
                    "is_closed": True,
                }
                for candle in self.candle_book.get(symbol, "5m")
            ]

        self.correlation_provider = KlineCorrelationProvider(
            self.repository,
            candle_loader,
            lookback_candles=(
                risk_config.correlation.lookback_candles
                if risk_config is not None else 200
            ),
        )
        self.runtime = ShadowTradeManagerRuntime(
            initial_cash=cash,
            fee_rate=fee,
            execution_adapter=self.adapter,
            risk_config=risk_config or RiskConfig(),
            position_repository=self.repository,
            correlation_provider=self.correlation_provider,
            paper_state_store_enabled=False,
        )
        # Keep lifecycle calculations consistent with the adapter's actual fee.
        calculator = PositionCalculator(entry_fee_rate=fee, exit_fee_rate=fee)
        self.runtime.calculator = calculator
        self.runtime.position_risk.calculator = calculator
        self.runtime.facade.calculator = calculator

        if (
            not self.runtime.execution_profile.is_paper
            or self.runtime.execution_profile.live_enabled
            or type(self.runtime.execution_adapter) is not PaperExecutionAdapter
            or self.runtime.execution_gateway.source.name != "PAPER"
        ):
            raise RuntimeError("PaperTradeManagerReplay requires the concrete PAPER-only runtime")

        self._original_close_spot = self.runtime.execution_gateway.close_spot
        self.runtime.execution_gateway.close_spot = self._close_spot_with_replay_fill

    @property
    def fill_records(self) -> tuple[LifecycleFillRecord, ...]:
        return tuple(self._fill_records)

    def _set_market_mark(
        self,
        symbol: str,
        price: float,
        context: Mapping[str, float],
    ) -> None:
        symbol = _normalized_symbol(symbol)
        mark = float(price)
        spread = float(context["spread_percent"])
        half_spread = spread / 200.0
        bid = mark * (1.0 - half_spread)
        ask = mark * (1.0 + half_spread)
        self.runtime.update_market(
            symbol,
            price=mark,
            bid=bid,
            ask=ask,
            spread_percent=spread,
            atr=float(context["atr"]),
            volume_usdt=float(context["volume_usdt"]),
            ema100=float(context["ema100"]),
            volatility=float(context["volatility"]),
        )

    def open_approved_candidate(
        self,
        *,
        symbol: str,
        trade_mode: str,
        reference_entry_price: float,
        stop_loss: float,
        market_context: Mapping[str, Any],
        strategy_snapshot: Mapping[str, Any] | None = None,
    ) -> Position | None:
        """Open a pre-approved candidate through real Part-6/Facade/Core/Paper code."""
        if not self.clock._active or time.time() != self.clock.now():
            raise RuntimeError("entry must run while the supplied ReplayClock is active")
        normalized_symbol = _normalized_symbol(symbol)
        mode = str(trade_mode or "").strip().upper()
        if mode not in {"SCALP", "SWING"}:
            raise ValueError("trade_mode must be SCALP or SWING")
        try:
            reference = float(reference_entry_price)
            stop = float(stop_loss)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("entry and stop prices must be finite") from exc
        if not math.isfinite(reference) or reference <= 0:
            raise ValueError("reference_entry_price must be positive and finite")
        if not math.isfinite(stop) or stop <= 0 or stop >= reference:
            raise ValueError("stop_loss must be positive and below reference entry")

        self._entry_attempts += 1
        context = _market_context(
            atr=market_context.get("atr", 0.0),
            volume_usdt=market_context.get("volume_usdt", 0.0),
            spread_percent=market_context.get("spread_percent", 0.0),
            ema100=market_context.get("ema100", 0.0),
            volatility=market_context.get("volatility", 0.0),
        )
        self._market_contexts[normalized_symbol] = context
        self._set_market_mark(normalized_symbol, reference, context)

        unit_fill = self.execution_model.fill(
            side="BUY",
            quantity=1.0,
            reference_price=reference,
            spread_percent=context["spread_percent"],
        )
        # Part-6 sees the reference market price; the concrete Paper adapter
        # receives the modeled adverse execution price. Production is untouched.
        self.adapter.set_market_price(normalized_symbol, unit_fill.fill_price)
        position = self.runtime.open_position(
            normalized_symbol,
            reference,
            stop,
            trade_mode=mode,
            strategy_snapshot=dict(strategy_snapshot or {}),
            strategy_snapshot_captured_at=self.clock.now(),
        )
        if position is None:
            self._entry_rejected += 1
            diagnostic = self.runtime.last_entry_diagnostics.get(normalized_symbol, {}) or {}
            self._entry_rejections.append({
                "symbol": normalized_symbol,
                "trade_mode": mode,
                "reason": str(
                    diagnostic.get("risk_reason")
                    or diagnostic.get("result")
                    or "PAPER_RUNTIME_REJECTED"
                ),
                "timestamp": self.clock.now(),
            })
            self.adapter.set_market_price(normalized_symbol, reference)
            return None

        if not math.isclose(
            position.entry_price,
            unit_fill.fill_price,
            rel_tol=1e-12,
            abs_tol=1e-12,
        ):
            raise RuntimeError("Paper adapter fill does not match the replay entry fill model")
        self._entry_filled += 1
        self._fill_records.append(
            LifecycleFillRecord(
                position_id=str(position.position_id),
                venue=self.venue,
                symbol=normalized_symbol,
                trade_mode=mode,
                side="BUY",
                phase="ENTRY",
                reference_price=reference,
                fill_price=float(position.entry_price),
                quantity=float(position.quantity),
                fee=float(position.entry_fee),
                spread_percent=context["spread_percent"],
                slippage_percent=self.execution_model.slippage_rate * 100.0,
            )
        )
        return position

    def _close_spot_with_replay_fill(
        self,
        *,
        symbol: str,
        quantity: float,
        client_order_id: str | None = None,
        execution_price: float | None = None,
    ):
        normalized_symbol = _normalized_symbol(symbol)
        context = self._bar_contexts.get(normalized_symbol)
        if context is None:
            raise RuntimeError("Paper close attempted outside a replay market bar")
        matching = [
            position
            for position in self.repository.get_open_positions()
            if str(position.exit_metadata.get("pending_close_client_order_id") or "")
            == str(client_order_id or "")
        ]
        if len(matching) != 1:
            raise RuntimeError("replay close could not uniquely identify its Trade Manager position")
        position = matching[0]
        trade_mode = str(
            position.entry_metadata.get("trade_mode")
            or position.metadata.get("trade_mode")
            or "UNKNOWN"
        ).upper()
        gap_positions = context["gap_position_ids"]
        if execution_price is not None and position.position_id in gap_positions:
            reference = float(context["candle"].open)
        elif execution_price is not None:
            reference = float(execution_price)
        else:
            reference = self.adapter.get_market_price(normalized_symbol)

        fill = self.execution_model.fill(
            side="SELL",
            quantity=float(quantity),
            reference_price=reference,
            spread_percent=float(context["market_context"]["spread_percent"]),
        )
        outcome = self._original_close_spot(
            symbol=normalized_symbol,
            quantity=quantity,
            client_order_id=client_order_id,
            execution_price=fill.fill_price,
        )
        if outcome.success and outcome.executed_quantity > 0:
            self._fill_records.append(
                LifecycleFillRecord(
                    position_id=str(position.position_id),
                    venue=self.venue,
                    symbol=normalized_symbol,
                    trade_mode=trade_mode,
                    side="SELL",
                    phase=str(context["phase"]),
                    reference_price=reference,
                    fill_price=float(outcome.average_price),
                    quantity=float(outcome.executed_quantity),
                    fee=float(outcome.commission or 0.0),
                    spread_percent=float(context["market_context"]["spread_percent"]),
                    slippage_percent=self.execution_model.slippage_rate * 100.0,
                    client_order_id=str(client_order_id or "") or None,
                    gap_through_stop=position.position_id in gap_positions,
                )
            )
        return outcome

    def advance_market_batch(
        self,
        candles: Mapping[str, ReplayCandle],
        market_contexts: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Advance aligned OHLC bars in a conservative OPEN -> LOW -> HIGH -> CLOSE path.

        LOW is deliberately processed before HIGH. With OHLC-only input the true
        intrabar order is unknown; this adverse-first path prevents a new high in
        the same bar from retroactively protecting against an earlier low.
        Every currently active symbol must be included, so another position is
        never evaluated against a stale prior-bar mark.
        """
        if not self.clock._active or time.time() != self.clock.now():
            raise RuntimeError("market replay must run while the supplied ReplayClock is active")
        if not isinstance(candles, Mapping) or not candles:
            raise ValueError("candles must be a non-empty symbol mapping")
        normalized_bars: dict[str, ReplayCandle] = {}
        for raw_symbol, candle in candles.items():
            symbol = _normalized_symbol(raw_symbol)
            if not isinstance(candle, ReplayCandle) or candle.symbol != symbol:
                raise ValueError("each candle must match its normalized symbol key")
            normalized_bars[symbol] = candle
        times = {
            (candle.open_time_ms, candle.close_time_ms)
            for candle in normalized_bars.values()
        }
        if len(times) != 1:
            raise ValueError("all symbols in one market batch must share open and close timestamps")

        active_positions = self.repository.get_open_positions()
        active_symbols = {str(position.symbol).upper() for position in active_positions}
        missing = active_symbols.difference(normalized_bars)
        if missing:
            raise ValueError(
                "fresh bars are required for every active symbol; missing="
                + ",".join(sorted(missing))
            )

        supplied_contexts = {
            _normalized_symbol(key): value
            for key, value in (market_contexts or {}).items()
        }
        contexts: dict[str, dict[str, float]] = {}
        for symbol in normalized_bars:
            raw = supplied_contexts.get(symbol, self._market_contexts.get(symbol))
            if raw is None:
                raise ValueError(f"market context is required for {symbol}")
            contexts[symbol] = _market_context(
                atr=raw.get("atr", 0.0),
                volume_usdt=raw.get("volume_usdt", 0.0),
                spread_percent=raw.get("spread_percent", 0.0),
                ema100=raw.get("ema100", 0.0),
                volatility=raw.get("volatility", 0.0),
            )
            self._market_contexts[symbol] = contexts[symbol]

        gap_positions: dict[str, set[str]] = {symbol: set() for symbol in normalized_bars}
        for position in active_positions:
            candle = normalized_bars[str(position.symbol).upper()]
            if candle.open <= float(position.stop_loss):
                gap_positions[str(position.symbol).upper()].add(str(position.position_id))

        phases = (
            ("OPEN", "open", "open_time_ms"),
            ("LOW", "low", "close_time_ms"),
            ("HIGH", "high", "close_time_ms"),
            ("CLOSE", "close", "close_time_ms"),
        )
        results: list[dict[str, Any]] = []
        first_candle = next(iter(normalized_bars.values()))
        try:
            for phase, price_field, clock_field in phases:
                timestamp_ms = (
                    first_candle.open_time_ms
                    if clock_field == "open_time_ms"
                    else first_candle.close_time_ms
                )
                self.clock.advance_to_ms(timestamp_ms)
                self._bar_contexts = {
                    symbol: {
                        "candle": candle,
                        "market_context": contexts[symbol],
                        "gap_position_ids": gap_positions[symbol],
                        "phase": phase,
                    }
                    for symbol, candle in normalized_bars.items()
                }
                for symbol, candle in normalized_bars.items():
                    self._set_market_mark(symbol, float(getattr(candle, price_field)), contexts[symbol])
                watchdog = self.runtime.run_exit_watchdog()
                results.append({
                    "phase": phase,
                    "evaluated": int(getattr(watchdog, "evaluated", 0) or 0),
                    "exit_signals": int(getattr(watchdog, "exit_signals", 0) or 0),
                    "closed": int(getattr(watchdog, "closed", 0) or 0),
                    "failed": int(getattr(watchdog, "failed", 0) or 0),
                    "timestamp_ms": timestamp_ms,
                })
                self._watchdog_results.append(dict(results[-1]))
        finally:
            self._bar_contexts = {}
        return tuple(results)

    def snapshot(self) -> dict[str, Any]:
        closed = self.repository.get_closed_positions()
        active = self.repository.get_open_positions()

        def lane_rows(rows: list[Position], lane: str) -> list[Position]:
            return [
                position for position in rows
                if str(
                    position.entry_metadata.get("trade_mode")
                    or position.metadata.get("trade_mode")
                    or "UNKNOWN"
                ).upper() == lane
            ]

        by_trade_mode = {}
        for lane in ("SCALP", "SWING"):
            lane_closed = lane_rows(closed, lane)
            lane_open = lane_rows(active, lane)
            by_trade_mode[lane] = {
                "open_positions": len(lane_open),
                "closed_positions": len(lane_closed),
                "wins": sum(position.realized_pnl > 0 for position in lane_closed),
                "losses": sum(position.realized_pnl < 0 for position in lane_closed),
                "net_pnl_after_fees": sum(float(position.realized_pnl) for position in lane_closed),
                "fees": sum(float(position.total_fees) for position in lane_closed),
            }
        return {
            "venue": self.venue,
            "paper_only": True,
            "live_enabled": False,
            "entry_attempts_after_external_approval": self._entry_attempts,
            "entry_filled": self._entry_filled,
            "entry_rejected_by_trade_manager": self._entry_rejected,
            "entry_rejections": list(self._entry_rejections),
            "by_trade_mode": by_trade_mode,
            "cash": float(self.adapter.balance.cash),
            "assets": dict(self.adapter.balance.assets),
            "open_positions": len(active),
            "closed_positions": len(closed),
            "wins": sum(position.realized_pnl > 0 for position in closed),
            "losses": sum(position.realized_pnl < 0 for position in closed),
            "net_pnl_after_fees": sum(float(position.realized_pnl) for position in closed),
            "fees": sum(float(position.total_fees) for position in closed),
            "fill_records": len(self._fill_records),
        }

    def shutdown(self) -> None:
        self.adapter.disconnect()
