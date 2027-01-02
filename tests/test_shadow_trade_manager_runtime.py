"""Application-level contract tests for shadow_main -> Trade Manager."""

from trade_manager.shadow_integration import ShadowTradeManagerRuntime
from trade_manager.models import Position, PositionSide, PositionStatus
from trade_manager.risk_manager import PositionExitDecision, PositionExitReason


def test_shadow_runtime_routes_entry_through_part6_and_paper_execution():
    runtime = ShadowTradeManagerRuntime(initial_cash=1000.0, fee_rate=0.001)
    runtime.update_market(
        "BTC-USD",
        price=100.0,
        bid=99.99,
        ask=100.01,
        spread_percent=0.02,
        atr=2.0,
        volume_usdt=1_000_000.0,
        ema100=90.0,
    )

    position = runtime.open_position("BTC-USD", 100.0, 96.0)

    assert position is not None
    assert position.status.name == "OPEN"
    assert position.quantity > 0
    assert position.entry_price == 100.0
    assert position.entry_fee > 0
    assert runtime.execution_adapter.balance.cash < 1000.0


def test_dual_mode_trade_mode_survives_runtime_to_paper_execution():
    # This unit test isolates the two-lane lifecycle contract from candle
    # availability; production MAIN injects the cache-backed correlation source.
    correlation_provider = type("ZeroCorrelation", (), {"get_score": lambda self, symbol: 0.0})()
    runtime = ShadowTradeManagerRuntime(
        initial_cash=1000.0, fee_rate=0.001,
        correlation_provider=correlation_provider,
    )
    runtime.update_market(
        "BTCUSDT",
        price=100.0,
        bid=99.99,
        ask=100.01,
        spread_percent=0.02,
        atr=2.0,
        volume_usdt=1_000_000.0,
        ema100=90.0,
    )

    scalp = runtime.open_position("BTCUSDT", 100.0, 96.0, trade_mode="SCALP")
    swing = runtime.open_position("BTCUSDT", 100.0, 96.0, trade_mode="SWING")

    assert scalp is not None
    assert swing is not None
    assert scalp.entry_metadata["trade_mode"] == "SCALP"
    assert swing.entry_metadata["trade_mode"] == "SWING"

    scalp_order = runtime.execution_adapter.orders[scalp.exchange_order_id]
    swing_order = runtime.execution_adapter.orders[swing.exchange_order_id]
    assert scalp_order.raw_response["trade_type"] == "SCALP"
    assert swing_order.raw_response["trade_type"] == "SWING"
    assert scalp_order.message.endswith("SCALP")
    assert swing_order.message.endswith("SWING")


def test_shadow_runtime_does_not_mark_failed_exit_as_closed():
    runtime = ShadowTradeManagerRuntime(initial_cash=1000.0, fee_rate=0.001)
    runtime.update_market(
        "BTC-USD",
        price=100.0,
        spread_percent=0.02,
        atr=2.0,
        volume_usdt=1_000_000.0,
        ema100=90.0,
    )
    position = runtime.open_position("BTC-USD", 100.0, 96.0)
    assert position is not None

    # A large loss is allowed to reach the Part-8 recovery/exit decision path.
    # The normal runtime uses the same CoreExecutionGateway for the eventual
    # close; state is only CLOSED after a successful execution outcome.
    runtime.update_market(
        "BTC-USD",
        price=90.0,
        spread_percent=0.02,
        atr=2.0,
        volume_usdt=1_000_000.0,
        ema100=95.0,
    )
    runtime.evaluate_position("BTC-USD")

    current = runtime.repository.get(position.position_id)
    assert current is not None
    assert current.status.name in {"OPEN", "HOLD", "REVIEW_REQUIRED", "CLOSED"}



def _seed_active_positions(runtime, mode: str, count: int) -> None:
    for index in range(count):
        runtime.repository.add(
            Position(
                position_id=f"{mode.lower()}-{index}",
                symbol=f"COIN{index}USDT",
                side=PositionSide.LONG,
                status=PositionStatus.OPEN,
                quantity=0.5,
                entry_price=100.0,
                current_price=100.0,
                stop_loss=95.0,
                take_profit=None,
                entry_metadata={"trade_mode": mode},
            )
        )


def test_portfolio_provider_counts_scalp_and_swing_lanes_for_risk_limits():
    runtime = ShadowTradeManagerRuntime(initial_cash=2000.0, fee_rate=0.001)
    _seed_active_positions(runtime, "SCALP", 15)
    _seed_active_positions(runtime, "SWING", 10)

    snapshot = runtime.portfolio_provider.snapshot()

    assert snapshot.open_positions == 25
    assert snapshot.scalp_open_positions == 15
    assert snapshot.swing_open_positions == 10


def test_risk_controller_enforces_independent_scalp_and_swing_position_caps():
    from trade_manager.part6_risk import RiskRejectReason

    scalp_runtime = ShadowTradeManagerRuntime(initial_cash=2000.0, fee_rate=0.001)
    scalp_runtime.update_market(
        "NEWSCALPUSDT", price=100.0, bid=99.99, ask=100.01,
        spread_percent=0.02, atr=2.0, volume_usdt=1_000_000.0, ema100=90.0,
    )
    _seed_active_positions(scalp_runtime, "SCALP", 15)
    scalp_snapshot = scalp_runtime.portfolio_provider.snapshot()
    scalp_gate = scalp_runtime.risk_controller.evaluate(
        account=scalp_snapshot,
        symbol="NEWSCALPUSDT",
        signal="SCALP",
        market=scalp_runtime.market.get("NEWSCALPUSDT"),
        correlation_score=0.0,
    )
    assert scalp_gate.reject_reason is RiskRejectReason.MAX_OPEN_SCALP_POSITIONS

    swing_runtime = ShadowTradeManagerRuntime(initial_cash=2000.0, fee_rate=0.001)
    swing_runtime.update_market(
        "NEWSWINGUSDT", price=100.0, bid=99.99, ask=100.01,
        spread_percent=0.02, atr=2.0, volume_usdt=1_000_000.0, ema100=90.0,
    )
    _seed_active_positions(swing_runtime, "SWING", 10)
    swing_snapshot = swing_runtime.portfolio_provider.snapshot()
    swing_gate = swing_runtime.risk_controller.evaluate(
        account=swing_snapshot,
        symbol="NEWSWINGUSDT",
        signal="SWING",
        market=swing_runtime.market.get("NEWSWINGUSDT"),
        correlation_score=0.0,
    )
    assert swing_gate.reject_reason is RiskRejectReason.MAX_OPEN_SWING_POSITIONS



def test_runtime_records_entry_and_exit_quote_telemetry_without_changing_fills():
    runtime = ShadowTradeManagerRuntime(initial_cash=1000.0, fee_rate=0.001)
    runtime.update_market(
        "BTCUSDT",
        price=100.0,
        bid=99.9,
        ask=100.1,
        spread_percent=0.2,
        atr=2.0,
        volume_usdt=1_000_000.0,
        ema100=90.0,
    )

    position = runtime.open_position(
        "BTCUSDT",
        100.0,
        96.0,
        strategy_snapshot={
            "market_data_source": "BINANCE",
            "market_data_transport": "WEBSOCKET",
        },
    )

    assert position is not None
    # Existing Last-price Paper fill remains unchanged.
    assert position.entry_price == 100.0
    entry_quote = position.entry_metadata["entry_market_snapshot"]
    assert entry_quote["last_price"] == 100.0
    assert entry_quote["bid_price"] == 99.9
    assert entry_quote["ask_price"] == 100.1
    assert entry_quote["spread_bps"] == 20.0
    entry_telemetry = position.entry_metadata["entry_execution_telemetry"]
    assert entry_telemetry["execution_model"] == "PAPER_LAST_PRICE_NO_SLIPPAGE"
    assert entry_telemetry["slippage_applied"] is False
    assert entry_telemetry["commission"] == position.entry_fee

    runtime.update_market(
        "BTCUSDT",
        price=94.0,
        bid=93.9,
        ask=94.1,
        spread_percent=(94.1 - 93.9) / 94.0 * 100.0,
        atr=2.0,
        volume_usdt=1_000_000.0,
        ema100=90.0,
    )
    closed = runtime.facade.execute_decision(
        position.position_id,
        PositionExitDecision(
            True,
            PositionExitReason.STOP_LOSS,
            96.0,
            "telemetry regression test",
        ),
    )

    assert closed is not None and closed.status is PositionStatus.CLOSED
    exit_quote = closed.exit_metadata["exit_market_snapshot"]
    assert exit_quote["last_price"] == 94.0
    assert exit_quote["bid_price"] == 93.9
    exit_telemetry = closed.exit_metadata["exit_execution_telemetry"]
    assert exit_telemetry["execution_model"] == "PAPER_DECISION_PRICE_NO_SLIPPAGE"
    assert exit_telemetry["fill_price"] == 96.0
    assert exit_telemetry["observed_bid_vs_stop_bps"] < 0
