from __future__ import annotations

import math

import pytest

from core.models import Position, PositionStatus
from core.portfolio_engine import PortfolioEngine


def _position(quantity: float = 10.0, entry_price: float = 100.0) -> Position:
    return Position(
        symbol="BTCUSDT",
        quantity=quantity,
        entry_price=entry_price,
        highest_price=entry_price,
        stop_loss=90.0,
        take_profit=120.0,
    )


@pytest.mark.parametrize("bad_balance", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_portfolio_engine_rejects_invalid_initial_balance(bad_balance):
    with pytest.raises(ValueError, match="finite and non-negative"):
        PortfolioEngine(bad_balance)


def test_portfolio_engine_rejects_infinite_position_size_before_mutation():
    engine = PortfolioEngine(2000.0)
    with pytest.raises(ValueError, match="finite"):
        engine.open_position(_position(quantity=float("inf")))
    assert engine.total_open_positions() == 0
    assert engine.available_balance() == pytest.approx(2000.0)


def test_portfolio_engine_ignores_non_finite_market_prices():
    engine = PortfolioEngine(2000.0)
    engine.open_position(_position())
    before = engine.snapshot.equity
    engine.update_position_price("BTCUSDT", float("nan"))
    engine.update_position_price("BTCUSDT", float("inf"))
    assert engine.snapshot.equity == pytest.approx(before)
    assert engine.get_position("BTCUSDT").runtime.last_price == pytest.approx(100.0)


def test_three_partial_closes_accumulate_entry_fees_exit_fees_and_pnl_once():
    engine = PortfolioEngine(2000.0)
    engine.open_position(_position())

    first = engine.partial_close("BTCUSDT", 4.0, 90.0)
    assert first is not None
    assert first.quantity == pytest.approx(6.0)
    assert first.fees_paid == pytest.approx(1.36)
    assert first.realized_profit == pytest.approx(-40.76)

    second = engine.partial_close("BTCUSDT", 3.0, 95.0)
    assert second is not None
    assert second.quantity == pytest.approx(3.0)
    assert second.fees_paid == pytest.approx(1.645)
    assert second.realized_profit == pytest.approx(-56.345)

    closed = engine.partial_close("BTCUSDT", 3.0, 110.0)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert closed.quantity == pytest.approx(10.0)
    assert closed.runtime.remaining_quantity == pytest.approx(0.0)
    assert closed.realized_profit == pytest.approx(-26.975)
    assert closed.fees_paid == pytest.approx(1.975)
    assert engine.snapshot.realized_profit == pytest.approx(-26.975)
    assert engine.available_balance() == pytest.approx(1973.025)
    assert engine.total_open_positions() == 0

    trade = engine.trade_ledger.last_trade()
    assert trade is not None
    assert trade.quantity == pytest.approx(10.0)
    assert trade.gross_profit == pytest.approx(-25.0)
    assert trade.fees == pytest.approx(1.975)
    assert trade.net_profit == pytest.approx(-26.975)
    assert engine.trade_ledger.total_trades() == 1


def test_partial_close_then_final_close_records_full_trade_once():
    engine = PortfolioEngine(2000.0)
    engine.open_position(_position())

    engine.partial_close("BTCUSDT", 4.0, 90.0)
    closed = engine.close_position("BTCUSDT", 95.0, exit_reason="STOP_LOSS")

    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert closed.quantity == pytest.approx(10.0)
    assert closed.realized_profit == pytest.approx(-71.93)
    assert closed.fees_paid == pytest.approx(1.93)
    assert engine.snapshot.realized_profit == pytest.approx(-71.93)
    assert engine.available_balance() == pytest.approx(1928.07)
    assert engine.trade_ledger.total_trades() == 1
    trade = engine.trade_ledger.last_trade()
    assert trade.quantity == pytest.approx(10.0)
    assert trade.gross_profit == pytest.approx(-70.0)
    assert trade.fees == pytest.approx(1.93)
    assert trade.net_profit == pytest.approx(-71.93)


def test_close_rejects_non_finite_exit_price_without_removing_position():
    engine = PortfolioEngine(2000.0)
    engine.open_position(_position())
    assert engine.close_position("BTCUSDT", float("nan")) is None
    assert engine.get_position("BTCUSDT") is not None
    assert engine.total_open_positions() == 1
    assert engine.trade_ledger.total_trades() == 0

def test_portfolio_engine_rejects_non_finite_partial_exit_without_mutation():
    engine = PortfolioEngine(2000.0)
    engine.open_position(_position())
    before_balance = engine.available_balance()
    before_quantity = engine.get_position("BTCUSDT").quantity

    assert engine.partial_close("BTCUSDT", float("inf"), 90.0) is None
    assert engine.partial_close("BTCUSDT", 1.0, float("nan")) is None
    assert engine.available_balance() == pytest.approx(before_balance)
    assert engine.get_position("BTCUSDT").quantity == pytest.approx(before_quantity)
    assert engine.trade_ledger.total_trades() == 0


def test_trade_ledger_keyword_add_trade_builds_closed_trade():
    engine = PortfolioEngine(2000.0)
    engine.open_position(_position())
    closed = engine.close_position("BTCUSDT", 110.0)
    assert closed is not None
    trade = engine.trade_ledger.last_trade()
    assert trade is not None
    assert trade.symbol == "BTCUSDT"
    assert trade.quantity == pytest.approx(10.0)
