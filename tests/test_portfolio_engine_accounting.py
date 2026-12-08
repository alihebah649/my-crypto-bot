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
    assert trade.exit_price == pytest.approx(97.5)
    assert trade.fill_details_complete is True
    assert [fill["quantity"] for fill in trade.fill_details] == pytest.approx([4.0, 3.0, 3.0])
    assert [fill["price"] for fill in trade.fill_details] == pytest.approx([90.0, 95.0, 110.0])
    assert math.fsum(fill["net_profit"] for fill in trade.fill_details) == pytest.approx(trade.net_profit)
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
    assert trade.exit_price == pytest.approx(93.0)
    assert trade.fill_details_complete is True
    assert [fill["quantity"] for fill in trade.fill_details] == pytest.approx([4.0, 6.0])
    assert [fill["price"] for fill in trade.fill_details] == pytest.approx([90.0, 95.0])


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



def test_legacy_position_with_partial_exit_is_not_silently_reconciled_as_a_new_trade():
    engine = PortfolioEngine(2000.0)
    position = _position()
    engine.open_position(position)

    # Emulate a position restored from the pre-accounting-version runtime.
    position.runtime.metadata.pop("accounting_version")
    position.runtime.metadata.pop("fill_details")
    position.runtime.metadata.pop("fill_details_complete")
    position.quantity = 6.0
    position.runtime.remaining_quantity = 6.0
    position.runtime.partial_exit_done = True
    position.runtime.last_partial_exit_price = 90.0
    position.runtime.realized_profit = -40.76
    position.realized_profit = -40.76
    position.fees_paid = 0.96

    assert engine.close_position("BTCUSDT", 95.0, exit_reason="STOP_LOSS") is None
    assert engine.partial_close("BTCUSDT", 1.0, 94.0) is None
    assert engine.get_position("BTCUSDT") is position
    assert position.runtime.metadata["accounting_reconciliation_required"] == "LEGACY_PARTIAL_HISTORY_MISSING"
    assert engine.trade_ledger.total_trades() == 0


def test_closed_trade_rejects_inconsistent_fill_aggregate():
    from core.models import ClosedTrade
    from datetime import datetime, timezone

    with pytest.raises(ValueError, match="weighted average fill price"):
        ClosedTrade(
            symbol="BTCUSDT",
            entry_time=datetime.now(timezone.utc),
            exit_time=datetime.now(timezone.utc),
            entry_price=100.0,
            exit_price=111.0,
            quantity=2.0,
            gross_profit=20.0,
            fees=0.42,
            net_profit=19.58,
            fill_details=[
                {
                    "quantity": 1.0, "price": 90.0, "gross_profit": -10.0,
                    "entry_fee": 0.1, "exit_fee": 0.09, "net_profit": -10.19,
                    "filled_at": "2026-12-08T00:00:00+00:00",
                },
                {
                    "quantity": 1.0, "price": 130.0, "gross_profit": 30.0,
                    "entry_fee": 0.1, "exit_fee": 0.13, "net_profit": 29.77,
                    "filled_at": "2026-12-08T00:00:01+00:00",
                },
            ],
            fill_details_complete=True,
        )

def test_corrupt_cumulative_fill_totals_are_rejected_before_balance_mutation():
    engine = PortfolioEngine(2000.0)
    engine.open_position(_position())
    position = engine.partial_close("BTCUSDT", 4.0, 90.0)
    assert position is not None

    metadata = position.runtime.metadata
    metadata["realized_gross_profit"] += 5.0
    balance_before = engine.available_balance()
    quantity_before = position.runtime.remaining_quantity
    realized_before = engine.snapshot.realized_profit
    fills_before = list(metadata["fill_details"])

    with pytest.raises(RuntimeError, match="fill history totals do not reconcile"):
        engine.partial_close("BTCUSDT", 1.0, 95.0)

    assert engine.available_balance() == pytest.approx(balance_before)
    assert position.runtime.remaining_quantity == pytest.approx(quantity_before)
    assert position.quantity == pytest.approx(quantity_before)
    assert engine.snapshot.realized_profit == pytest.approx(realized_before)
    assert metadata["fill_details"] == fills_before
    assert engine.trade_ledger.total_trades() == 0
