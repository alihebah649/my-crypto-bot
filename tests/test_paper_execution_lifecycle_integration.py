"""End-to-end Paper Trading execution/ownership lifecycle contracts."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.execution_models import OrderStatus
from trade_manager.models import PositionStatus
from trade_manager.shadow_integration import ShadowTradeManagerRuntime


MARKET = dict(
    bid=99.99,
    ask=100.01,
    spread_percent=0.02,
    atr=2.0,
    volume_usdt=1_000_000.0,
    volatility=0.02,
    ema100=90.0,
)


def build_runtime() -> ShadowTradeManagerRuntime:
    runtime = ShadowTradeManagerRuntime(initial_cash=1000.0, fee_rate=0.001)
    runtime.update_market("BTCUSDT", price=100.0, **MARKET)
    return runtime


def test_buy_then_successful_sell_closes_position_and_realizes_pnl():
    runtime = build_runtime()
    position = runtime.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None
    quantity = position.quantity
    assert runtime.execution_adapter.balance.assets["BTCUSDT"] == pytest.approx(quantity)

    # close_position's requested price is a lifecycle decision price; the
    # PaperExecutionAdapter fills at its current market price. Move the paper
    # market to the intended profitable execution price before closing.
    runtime.execution_adapter.market_prices["BTCUSDT"] = 110.0

    closed = runtime.facade.close_position(position.position_id, 110.0)

    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert closed.realized_pnl > 0.0
    assert runtime.execution_adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(0.0)

    # A closed Position must not be executable a second time.
    second_close = runtime.facade.close_position(position.position_id, 110.0)
    assert second_close is None
    assert runtime.execution_adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(0.0)


def test_failed_sell_preserves_owned_position_and_does_not_create_closed_pnl():
    runtime = build_runtime()
    position = runtime.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None
    quantity = position.quantity
    original_realized_pnl = position.realized_pnl
    original_status = position.status
    assert runtime.execution_adapter.balance.assets["BTCUSDT"] == pytest.approx(quantity)

    def rejected_sell(_request):
        return SimpleNamespace(
            status=OrderStatus.REJECTED,
            symbol="BTCUSDT",
            executed_quantity=0.0,
            average_price=0.0,
            exchange_order_id=None,
            client_order_id=None,
            fees=SimpleNamespace(total=0.0),
            message="forced paper sell rejection",
        )

    runtime.execution_adapter.execute = rejected_sell

    closed = runtime.facade.close_position(position.position_id, 90.0)
    stored = runtime.repository.get(position.position_id)

    assert closed is None
    assert stored is not None
    assert stored.status is original_status is PositionStatus.OPEN
    assert stored.quantity == pytest.approx(quantity)
    assert stored.realized_pnl == pytest.approx(original_realized_pnl)
    assert runtime.execution_adapter.balance.assets["BTCUSDT"] == pytest.approx(quantity)


def test_partial_sell_keeps_remaining_owned_quantity_open():
    runtime = build_runtime()
    position = runtime.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None
    original_quantity = position.quantity
    partial_fees = []

    # Keep the real Paper adapter for BUY, but make the SELL response a
    # deterministic PARTIALLY_FILLED result. The controller consumes it
    # through CoreExecutionGateway and retains the owned remainder.
    original_execute = runtime.execution_adapter.execute

    def partial_sell(request):
        executed = request.quantity / 2.0
        current_price = runtime.execution_adapter.market_prices[request.symbol]
        fee = executed * current_price * runtime.execution_adapter.fee_rate
        partial_fees.append(fee)
        runtime.execution_adapter.balance.assets[request.symbol] = original_quantity - executed
        runtime.execution_adapter.balance.cash += executed * current_price - fee
        return SimpleNamespace(
            status=OrderStatus.PARTIALLY_FILLED,
            symbol=request.symbol,
            executed_quantity=executed,
            average_price=current_price,
            exchange_order_id="PAPER-PARTIAL-1",
            client_order_id=request.client_order_id,
            fees=SimpleNamespace(total=fee),
            message="forced paper partial fill",
        )

    runtime.execution_adapter.execute = partial_sell

    result = runtime.facade.close_position(position.position_id, 105.0)
    stored = runtime.repository.get(position.position_id)

    assert result is not None
    assert stored is not None
    assert stored.status is PositionStatus.OPEN
    assert stored.quantity == pytest.approx(original_quantity / 2.0)
    assert runtime.execution_adapter.balance.assets["BTCUSDT"] == pytest.approx(original_quantity / 2.0)
    assert stored.realized_pnl == pytest.approx(-(position.entry_fee + partial_fees[0]))

    # Restore the genuine Paper adapter for the final tranche. The trade-level
    # exit audit must include both this fill and the earlier partial fill.
    runtime.execution_adapter.market_prices["BTCUSDT"] = 110.0
    runtime.execution_adapter.execute = original_execute
    closed = runtime.facade.close_position(position.position_id, 110.0)

    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    exit_meta = closed.exit_metadata
    assert exit_meta["exit_fill_history_complete"] is True
    assert len(exit_meta["exit_fill_records"]) == 2
    assert sum(fill["quantity"] for fill in exit_meta["exit_fill_records"]) == pytest.approx(original_quantity)
    assert exit_meta["weighted_average_exit_price"] == pytest.approx(105.0)
    assert exit_meta["exit_price"] == pytest.approx(110.0)
    assert sum(fill["gross_pnl"] for fill in exit_meta["exit_fill_records"]) == pytest.approx(closed.gross_pnl)
    assert sum(fill["commission"] for fill in exit_meta["exit_fill_records"]) == pytest.approx(closed.exit_fee)


def test_inconsistent_partial_close_metadata_is_rejected_before_paper_sell():
    runtime = build_runtime()
    position = runtime.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None
    quantity_before = runtime.execution_adapter.balance.assets["BTCUSDT"]
    position.exit_metadata = {
        "original_quantity": position.quantity * 2.0,
        "cumulative_closed_quantity": 0.0,
    }
    sell_calls = []
    original_execute = runtime.execution_adapter.execute

    def tracked_execute(request):
        if request.side.value == "SELL":
            sell_calls.append(request)
        return original_execute(request)

    runtime.execution_adapter.execute = tracked_execute

    result = runtime.facade.close_position(position.position_id, 90.0)

    assert result is None
    assert sell_calls == []
    stored = runtime.repository.get(position.position_id)
    assert stored is not None
    assert stored.status is PositionStatus.OPEN
    assert runtime.execution_adapter.balance.assets["BTCUSDT"] == pytest.approx(quantity_before)

@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("entry_price", float("nan")),
        ("entry_fee", float("nan")),
        ("exit_fee", float("inf")),
        ("gross_pnl", float("nan")),
        ("realized_pnl", float("-inf")),
        ("total_fees", float("nan")),
        ("metadata", None),
    ],
)
def test_corrupt_mutable_position_accounting_blocks_sell_before_execution(
    field, bad_value
):
    runtime = build_runtime()
    position = runtime.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None
    owned_quantity = runtime.execution_adapter.balance.assets["BTCUSDT"]
    sell_calls = []
    original_execute = runtime.execution_adapter.execute

    setattr(position, field, bad_value)

    def tracked_execute(request):
        if request.side.value == "SELL":
            sell_calls.append(request)
        return original_execute(request)

    runtime.execution_adapter.execute = tracked_execute
    result = runtime.facade.close_position(position.position_id, 90.0)

    assert result is None
    assert sell_calls == []
    assert runtime.execution_adapter.balance.assets["BTCUSDT"] == pytest.approx(
        owned_quantity
    )
    assert position.status is PositionStatus.OPEN

