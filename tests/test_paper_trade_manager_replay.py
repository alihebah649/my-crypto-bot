from __future__ import annotations

import pytest

from engine.paper_lifecycle_replay import (
    HistoricalCandleBook,
    ReplayCandle,
    ReplayClock,
    ReplayExecutionModel,
)
from engine.paper_trade_manager_replay import PaperTradeManagerReplay
from core.paper_execution_adapter import PaperExecutionAdapter
from trade_manager.models import PositionCloseReason, PositionStatus


def _candle(open_time, close_time, *, opening, high, low, close, volume=10_000.0):
    return {
        "open_time": open_time,
        "close_time": close_time,
        "open": opening,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "is_closed": True,
    }


def _market_context():
    return {
        "atr": 1.0,
        "volume_usdt": 2_000_000.0,
        "spread_percent": 0.1,
        "ema100": 99.0,
        "volatility": 0.01,
    }


def test_real_trade_manager_paper_open_and_stop_close_use_replay_fills():
    decision_ms = 1_700_000_000_000
    previous = _candle(
        decision_ms - 300_000,
        decision_ms - 1,
        opening=99.0,
        high=101.0,
        low=98.0,
        close=100.0,
    )
    next_bar = ReplayCandle.from_mapping(
        "BTCUSDT",
        "5m",
        _candle(
            decision_ms + 1,
            decision_ms + 300_000,
            opening=100.0,
            high=101.0,
            low=97.0,
            close=99.0,
        ),
    )
    book = HistoricalCandleBook({"BTCUSDT": {"5m": [previous, {
        "open_time": decision_ms + 1,
        "close_time": decision_ms + 300_000,
        "open": 100.0,
        "high": 101.0,
        "low": 97.0,
        "close": 99.0,
        "volume": 10_000.0,
        "is_closed": True,
    }]}})
    clock = ReplayClock(decision_ms / 1000.0)
    model = ReplayExecutionModel(fee_rate=0.001, slippage_rate=0.0005)

    with clock.activate():
        harness = PaperTradeManagerReplay(
            candle_book=book,
            clock=clock,
            initial_cash=1000.0,
            fee_rate=0.001,
            execution_model=model,
        )
        assert type(harness.adapter) is PaperExecutionAdapter
        assert harness.runtime.execution_gateway.source.name == "PAPER"
        assert harness.runtime.execution_profile.live_enabled is False

        position = harness.open_approved_candidate(
            symbol="BTCUSDT",
            trade_mode="SCALP",
            reference_entry_price=100.0,
            stop_loss=98.0,
            market_context=_market_context(),
            strategy_snapshot={"signal": "BUY", "scalp_score": 65},
        )

        assert position is not None
        assert position.status is PositionStatus.OPEN
        expected_entry = model.fill(
            side="BUY",
            quantity=1.0,
            reference_price=100.0,
            spread_percent=0.1,
        ).fill_price
        assert position.entry_price == pytest.approx(expected_entry)
        assert position.entry_fee == pytest.approx(
            position.quantity * expected_entry * 0.001
        )

        phases = harness.advance_market_batch(
            {"BTCUSDT": next_bar},
            {"BTCUSDT": _market_context()},
        )

        assert [phase["phase"] for phase in phases] == ["OPEN", "LOW", "HIGH", "CLOSE"]
        closed = harness.repository.get_closed_positions()
        assert len(closed) == 1
        result = closed[0]
        assert result.status is PositionStatus.CLOSED
        assert result.close_reason is PositionCloseReason.STOP_LOSS
        assert result.stop_loss == pytest.approx(98.0)

        fills = harness.fill_records
        assert [fill.side for fill in fills] == ["BUY", "SELL"]
        assert all(fill.venue == "MAIN" for fill in fills)
        assert all(fill.trade_mode == "SCALP" for fill in fills)
        exit_fill = fills[-1]
        expected_exit = model.fill(
            side="SELL",
            quantity=exit_fill.quantity,
            reference_price=98.0,
            spread_percent=0.1,
        ).fill_price
        assert exit_fill.phase == "LOW"
        assert exit_fill.reference_price == pytest.approx(98.0)
        assert exit_fill.fill_price == pytest.approx(expected_exit)
        assert result.total_fees == pytest.approx(
            result.entry_fee + result.exit_fee
        )
        expected_net = (
            (expected_exit - expected_entry) * result.exit_metadata.get("closed_quantity", result.quantity)
            - result.entry_fee
            - result.exit_fee
        )
        # The full synchronous Paper close retains the original quantity.
        assert result.realized_pnl == pytest.approx(expected_net)
        snapshot = harness.snapshot()
        assert snapshot["venue"] == "MAIN"
        assert snapshot["paper_only"] is True
        assert snapshot["live_enabled"] is False
        assert snapshot["entry_attempts_after_external_approval"] == 1
        assert snapshot["entry_filled"] == 1
        assert snapshot["entry_rejected_by_trade_manager"] == 0
        assert snapshot["open_positions"] == 0
        assert snapshot["closed_positions"] == 1
        assert snapshot["fees"] == pytest.approx(result.total_fees)
        assert snapshot["by_trade_mode"]["SCALP"]["closed_positions"] == 1
        assert snapshot["by_trade_mode"]["SWING"]["closed_positions"] == 0
        assert snapshot["by_trade_mode"]["SCALP"]["net_pnl_after_fees"] == pytest.approx(result.realized_pnl)
        harness.shutdown()


def test_real_trade_manager_gap_through_stop_fills_from_candle_open():
    decision_ms = 1_700_000_000_000
    previous = _candle(
        decision_ms - 300_000,
        decision_ms - 1,
        opening=99.0,
        high=101.0,
        low=98.0,
        close=100.0,
    )
    gap_bar = ReplayCandle.from_mapping(
        "BTCUSDT",
        "5m",
        _candle(
            decision_ms + 1,
            decision_ms + 300_000,
            opening=95.0,
            high=97.0,
            low=94.0,
            close=96.0,
        ),
    )
    book = HistoricalCandleBook({"BTCUSDT": {"5m": [previous, {
        "open_time": decision_ms + 1,
        "close_time": decision_ms + 300_000,
        "open": 95.0,
        "high": 97.0,
        "low": 94.0,
        "close": 96.0,
        "volume": 10_000.0,
        "is_closed": True,
    }]}})
    clock = ReplayClock(decision_ms / 1000.0)
    model = ReplayExecutionModel(fee_rate=0.001, slippage_rate=0.0005)

    with clock.activate():
        harness = PaperTradeManagerReplay(
            candle_book=book,
            clock=clock,
            initial_cash=1000.0,
            fee_rate=0.001,
            execution_model=model,
        )
        position = harness.open_approved_candidate(
            symbol="BTCUSDT",
            trade_mode="SWING",
            reference_entry_price=100.0,
            stop_loss=98.0,
            market_context=_market_context(),
        )
        assert position is not None

        harness.advance_market_batch({"BTCUSDT": gap_bar})

        closed = harness.repository.get_closed_positions()
        assert len(closed) == 1
        exit_fill = harness.fill_records[-1]
        assert exit_fill.side == "SELL"
        assert exit_fill.phase == "OPEN"
        assert exit_fill.gap_through_stop is True
        assert exit_fill.reference_price == pytest.approx(95.0)
        expected = model.fill(
            side="SELL",
            quantity=exit_fill.quantity,
            reference_price=95.0,
            spread_percent=0.1,
        ).fill_price
        assert exit_fill.fill_price == pytest.approx(expected)
        gap_snapshot = harness.snapshot()
        assert gap_snapshot["venue"] == "MAIN"
        assert gap_snapshot["by_trade_mode"]["SWING"]["closed_positions"] == 1
        assert gap_snapshot["by_trade_mode"]["SCALP"]["closed_positions"] == 0
        harness.shutdown()
