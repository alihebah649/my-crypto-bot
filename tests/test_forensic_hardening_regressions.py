from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from core.binance_market_stream import BinanceMarketStream
from core.binance_snapshot_consumer import BinanceSnapshotError, _normalise_candle
from core.bybit_market_stream import BybitMarketStream
from core.execution_adapter import BinanceExecutionAdapter, ExecutionAdapter
from core.execution_engine import ExecutionEngine
from core.execution_exceptions import ExecutionError, ExchangeError, NetworkError
from core.execution_models import ExecutionRequest, OrderSide, OrderStatus, OrderType, RetryPolicy
from core.execution_profile import AccountScope, ExecutionProfile
from core.account_connection import AccountConnection, ConnectionState, CredentialReference
from core.execution_validator import ExecutionValidator
from core.okx_market_stream import OKXMarketStream
from core.paper_execution_adapter import PaperExecutionAdapter
from trade_manager.calculator import PositionCalculator
from trade_manager.controller import PositionController
from trade_manager.core_execution_gateway import CoreExecutionGateway
from trade_manager.integration_contracts import (
    ExecutionOutcome,
    ExecutionOutcomeRecord,
    ExecutionSide,
    ExecutionRequest as TradeManagerExecutionRequest,
    RiskSizingRequest,
)
from trade_manager.models import Position, PositionSide, PositionStatus
from trade_manager.risk_manager import PositionExitDecision, PositionExitReason
from trade_manager.repository import PositionRepository
from trade_manager.shadow_integration import ShadowMarketState, ShadowTradeManagerRuntime


def test_shadow_market_state_rejects_non_finite_values_without_mutating_state():
    market = ShadowMarketState()
    with pytest.raises(ValueError, match="finite"):
        market.update("BTCUSDT", price=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        market.update("BTCUSDT", price=100.0, atr=float("inf"))
    assert market.price == {}


def test_paper_adapter_rejects_non_finite_market_price_and_restore_values():
    adapter = PaperExecutionAdapter(initial_cash=1000.0)
    with pytest.raises(ValueError, match="finite"):
        adapter.set_market_price("BTCUSDT", float("nan"))

    payload = adapter.export_snapshot()
    payload["cash"] = float("inf")
    with pytest.raises(ValueError, match="finite"):
        adapter.restore_snapshot(payload)


@pytest.mark.parametrize("bad_side", ["SHORT", "BUY_OR_SELL", object()])
def test_execution_validator_rejects_unknown_order_side(bad_side):
    request = ExecutionRequest(symbol="BTCUSDT", side=bad_side, quantity=1.0)
    report = ExecutionValidator().validate(request)
    assert report.valid is False
    assert any("side" in error.lower() for error in report.errors)


def test_binance_side_conversion_never_defaults_unknown_side_to_sell():
    adapter = BinanceExecutionAdapter("placeholder", "placeholder")
    with pytest.raises(ExchangeError, match="Unsupported order side"):
        adapter._convert_side("UNRECOGNISED")


def test_shadow_runtime_rejects_non_paper_execution_adapter():
    adapter = BinanceExecutionAdapter("placeholder", "placeholder")
    with pytest.raises(ValueError, match="PaperExecutionAdapter"):
        ShadowTradeManagerRuntime(execution_adapter=adapter)


def test_all_venue_streams_drop_non_finite_candles():
    binance = BinanceMarketStream(["BTCUSDT"])
    binance._consume_kline(
        {"s": "BTCUSDT", "k": {"i": "5m", "t": 1000, "T": 300999,
         "o": "NaN", "h": "102", "l": "99", "c": "101", "v": "1", "x": True}},
        now=1_700_000_000.0,
    )
    assert binance.get_latest_kline("BTCUSDT", "5m") is None

    bybit = BybitMarketStream(["BTCUSDT"], intervals=("5m",))
    bybit._consume_kline(
        {"topic": "kline.5.BTCUSDT", "data": [{"start": 1000, "end": 300999,
         "open": "100", "high": "Infinity", "low": "99", "close": "101",
         "volume": "1", "confirm": True}]},
        now=1_700_000_000.0,
    )
    assert bybit.get_kline_history("BTCUSDT", "5m", 5) == []

    okx = OKXMarketStream(["BTCUSDT"], intervals=("5m",))
    okx._consume_kline(
        [["1000", "100", "102", "99", "NaN", "1", "100", "100", "1"]],
        "BTCUSDT", "candle5m", 1_700_000_000.0, "1",
    )
    assert okx.get_latest_kline("BTCUSDT", "5m") is None


def test_snapshot_candle_rejects_nan_inf_and_inconsistent_ohlc():
    base = {
        "open_time": 1000, "close_time": 1999,
        "open": "100", "high": "102", "low": "99", "close": "101", "volume": "1",
    }
    assert _normalise_candle(base)["close"] == 101.0
    for field, value in (("close", "NaN"), ("high", "Infinity"), ("volume", "NaN")):
        bad = dict(base)
        bad[field] = value
        with pytest.raises(BinanceSnapshotError):
            _normalise_candle(bad)
    bad = dict(base, high="98")
    with pytest.raises(BinanceSnapshotError, match="inconsistent"):
        _normalise_candle(bad)


class _QueueExecutionGateway:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    def close_spot(self, **kwargs):
        return self.outcomes.pop(0)


def _close_outcome(executed_quantity: float, average_price: float, commission: float, outcome):
    return ExecutionOutcomeRecord(
        success=True,
        outcome=outcome,
        symbol="BTCUSDT",
        side=ExecutionSide.SELL,
        requested_quantity=10.0,
        executed_quantity=executed_quantity,
        average_price=average_price,
        commission=commission,
    )


def test_partial_close_pnl_and_fees_accumulate_until_final_fill():
    position = Position(
        position_id="POS-PARTIAL-1",
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        status=PositionStatus.OPEN,
        quantity=10.0,
        entry_price=100.0,
        current_price=100.0,
        stop_loss=90.0,
        take_profit=None,
        entry_fee=1.0,
        total_fees=1.0,
        metadata={"entry_fee_is_actual": True},
    )
    repository = PositionRepository()
    repository.add(position)
    gateway = _QueueExecutionGateway([
        _close_outcome(4.0, 90.0, 0.36, ExecutionOutcome.PARTIAL),
        _close_outcome(6.0, 95.0, 0.57, ExecutionOutcome.SUCCESS),
    ])
    controller = PositionController(None, repository, gateway)
    calculator = PositionCalculator(entry_fee_rate=0.001, exit_fee_rate=0.001)
    decision = PositionExitDecision(
        should_exit=True, reason=PositionExitReason.STOP_LOSS,
        exit_price=90.0, message="test partial close",
    )

    partial = controller.execute_exit_decision(position.position_id, decision, calculator)
    assert partial is not None
    assert partial.status is PositionStatus.OPEN
    assert partial.quantity == pytest.approx(6.0)
    assert partial.gross_pnl == pytest.approx(-40.0)
    assert partial.exit_fee == pytest.approx(0.36)
    assert partial.entry_fee == pytest.approx(1.0)
    assert partial.realized_pnl == pytest.approx(-41.36)
    assert partial.exit_metadata["cumulative_closed_quantity"] == pytest.approx(4.0)

    closed = controller.execute_exit_decision(position.position_id, decision, calculator)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert closed.quantity == pytest.approx(10.0)
    assert closed.gross_pnl == pytest.approx(-70.0)
    assert closed.entry_fee == pytest.approx(1.0)
    assert closed.exit_fee == pytest.approx(0.93)
    assert closed.total_fees == pytest.approx(1.93)
    assert closed.realized_pnl == pytest.approx(-71.93)
    assert closed.exit_metadata["cumulative_closed_quantity"] == pytest.approx(10.0)
    assert len(closed.exit_metadata["partial_exit_records"]) == 1


def test_runtime_passes_injected_correlation_provider_to_risk_gateway():
    provider = SimpleNamespace(get_score=lambda symbol: 0.0)
    runtime = ShadowTradeManagerRuntime(correlation_provider=provider)
    assert runtime.risk_gateway.correlation_provider is provider


def test_runtime_fails_closed_if_correlation_is_not_wired_with_existing_position():
    runtime = ShadowTradeManagerRuntime()
    runtime.update_market(
        "BTCUSDT", price=100.0, bid=99.99, ask=100.01, spread_percent=0.02,
        atr=2.0, volume_usdt=1_000_000.0, ema100=90.0,
    )
    runtime.update_market(
        "ETHUSDT", price=100.0, bid=99.99, ask=100.01, spread_percent=0.02,
        atr=2.0, volume_usdt=1_000_000.0, ema100=90.0,
    )
    first = runtime.open_position("BTCUSDT", 100.0, 96.0)
    assert first is not None
    runtime.risk_gateway.correlation_provider = SimpleNamespace(get_score=lambda symbol: None)

    approval = runtime.risk_gateway.approve(RiskSizingRequest(
        symbol="ETHUSDT", entry_price=100.0, stop_loss=96.0,
        account_equity=1000.0, free_balance=900.0, leverage=1.0,
    ))
    assert approval.approved is False
    assert approval.reason == "CORRELATION_DATA_UNAVAILABLE"


def test_runtime_rejects_infinite_entry_risk_values():
    runtime = ShadowTradeManagerRuntime()
    approval = runtime.risk_gateway.approve(RiskSizingRequest(
        symbol="BTCUSDT", entry_price=float("inf"), stop_loss=96.0,
        account_equity=1000.0, free_balance=1000.0, leverage=1.0,
    ))
    assert approval.approved is False
    assert approval.reason == "INVALID_ENTRY_PRICE"

def test_legacy_execution_order_rules_cannot_mark_nan_quantity_valid():
    from core.execution_exceptions import InvalidQuantityError

    request = ExecutionRequest(symbol="BTCUSDT", side=OrderSide.BUY, quantity=float("nan"))
    with pytest.raises(InvalidQuantityError):
        ExecutionValidator().validate_order_rules(request)
    assert request.validated is False


def test_execution_validator_rejects_unknown_order_type():
    request = ExecutionRequest(
        symbol="BTCUSDT", side=OrderSide.BUY,
        order_type="UNKNOWN", price=100.0, quantity=1.0,
    )
    report = ExecutionValidator().validate(request)
    assert report.valid is False
    assert any("order type" in error.lower() for error in report.errors)


def test_account_snapshot_and_registered_capital_reject_non_finite_values():
    from core.account_risk_gate import AccountExecutionSnapshot
    from core.account_connection import AccountConnection, CredentialReference
    from core.account_registry import AccountRole, RegisteredAccount
    from core.execution_profile import AccountScope, ExecutionProfile

    with pytest.raises(ValueError, match="finite"):
        AccountExecutionSnapshot(float("inf"), 100.0)
    connection = AccountConnection(
        connection_id="non-finite-capital",
        profile=ExecutionProfile(
            profile_id="non-finite-capital",
            exchange="BINANCE",
            account_scope=AccountScope.USER_SPOT,
            live_enabled=False,
        ),
        credential=CredentialReference("vault://test/non-finite-capital"),
    )
    with pytest.raises(ValueError, match="finite"):
        RegisteredAccount(
            connection=connection, role=AccountRole.FOLLOWER,
            capital_basis=float("nan"),
        )


def test_exchange_protection_rejects_non_finite_request_and_bad_exchange_values():
    from core.binance_protection import BinanceSpotProtection, ProtectionRequest

    with pytest.raises(ValueError, match="finite"):
        ProtectionRequest(
            "BTCUSDT", 1.0, 110.0, 90.0, float("nan")
        ).validate()
    assert BinanceSpotProtection.has_active_sell_protection(
        [{
            "side": "SELL", "status": "NEW", "type": "STOP_LOSS_LIMIT",
            "origQty": "NaN", "stopPrice": "90",
        }],
        quantity=1.0, stop_price=90.0,
    ) is False

def test_paper_adapter_rejects_overflow_without_mutating_account():
    from core.execution_models import ExecutionRequest as CoreExecutionRequest

    adapter = PaperExecutionAdapter(initial_cash=1e308, fee_rate=0.001)
    adapter.set_market_price("BTCUSDT", 1e308)
    before = adapter.export_snapshot()
    result = adapter.execute(CoreExecutionRequest(
        symbol="BTCUSDT", side=OrderSide.BUY, quantity=2.0,
    ))
    assert result.status.name == "REJECTED"
    assert adapter.export_snapshot() == before


def test_position_calculator_rejects_non_finite_fee_rates():
    with pytest.raises(ValueError, match="finite"):
        PositionCalculator(entry_fee_rate=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        PositionCalculator(exit_fee_rate=float("inf"))


def test_partial_close_rejects_exchange_overfill_without_mutating_position():
    position = Position(
        position_id="POS-OVERFILL-1", symbol="BTCUSDT",
        side=PositionSide.LONG, status=PositionStatus.OPEN,
        quantity=1.0, entry_price=100.0, current_price=100.0,
        stop_loss=90.0, take_profit=None,
    )
    repository = PositionRepository()
    repository.add(position)
    gateway = _QueueExecutionGateway([
        _close_outcome(1.5, 95.0, 0.0, ExecutionOutcome.SUCCESS),
    ])
    controller = PositionController(None, repository, gateway)
    decision = PositionExitDecision(
        should_exit=True, reason=PositionExitReason.STOP_LOSS,
        exit_price=90.0, message="test overfill",
    )
    result = controller.execute_exit_decision(
        position.position_id, decision,
        PositionCalculator(entry_fee_rate=0.001, exit_fee_rate=0.001),
    )
    assert result is None
    unchanged = repository.get(position.position_id)
    assert unchanged.status is PositionStatus.OPEN
    assert unchanged.quantity == pytest.approx(1.0)
    assert unchanged.gross_pnl == pytest.approx(0.0)

def test_binance_adapter_blocks_live_order_submission_and_cancel_by_default():
    adapter = BinanceExecutionAdapter("placeholder", "placeholder")
    with pytest.raises(ExchangeError, match="disabled"):
        adapter.execute(ExecutionRequest(symbol="BTCUSDT", side=OrderSide.BUY, quantity=1.0))
    with pytest.raises(ExchangeError, match="disabled"):
        adapter.cancel_order("BTCUSDT", "123")


def test_execution_engine_requires_explicit_live_authorization_for_binance():
    adapter = BinanceExecutionAdapter("placeholder", "placeholder")
    with pytest.raises(ValueError, match="live profile and AccountConnection"):
        ExecutionEngine(adapter)

    profile = ExecutionProfile(
        profile_id="engine-live",
        exchange="BINANCE",
        account_scope=AccountScope.BINANCE_LEAD_SPOT,
        account_ref="engine-live",
        live_enabled=True,
    )
    connection = AccountConnection(
        connection_id="engine-live",
        profile=profile,
        credential=CredentialReference("vault://test/engine-live"),
        state=ConnectionState.READY,
    )
    with pytest.raises(ValueError, match="live order mutations"):
        ExecutionEngine(adapter, execution_profile=profile, account_connection=connection)

    enabled_adapter = BinanceExecutionAdapter(
        "placeholder", "placeholder", live_orders_enabled=True
    )
    engine = ExecutionEngine(
        enabled_adapter, execution_profile=profile, account_connection=connection
    )
    assert engine.adapter is enabled_adapter


def test_binance_protection_disables_direct_order_mutations_by_default():
    from core.binance_protection import BinanceSpotProtection, ProtectionRequest

    client = SimpleNamespace(
        create_oco_order=lambda **kwargs: pytest.fail("must not submit OCO"),
        get_open_orders=lambda **kwargs: [],
        cancel_order=lambda **kwargs: pytest.fail("must not cancel"),
    )
    protection = BinanceSpotProtection(client)
    request = ProtectionRequest("BTCUSDT", 1.0, 110.0, 90.0, 89.0)
    with pytest.raises(RuntimeError, match="disabled"):
        protection.place_sell_protection(request)
    with pytest.raises(RuntimeError, match="disabled"):
        protection.cancel_order("BTCUSDT", "123")

def test_main_correlation_provider_returns_unavailable_not_zero_for_bad_data():
    from trade_manager.core_risk_providers import KlineCorrelationProvider as MainKlineCorrelationProvider
    from trade_manager.core_risk_providers import CallableCorrelationProvider

    repository = SimpleNamespace(
        get_open_positions=lambda: [SimpleNamespace(symbol="ETHUSDT", status="OPEN")]
    )
    provider = MainKlineCorrelationProvider(
        repository=repository,
        candle_loader=lambda symbol: [],
        minimum_observations=5,
    )
    assert provider.get_score("BTCUSDT") is None

    bad_callable = CallableCorrelationProvider(loader=lambda symbol: float("nan"))
    assert bad_callable.get_score("BTCUSDT") is None


def test_main_correlation_provider_rejects_non_finite_candle_values():
    from trade_manager.core_risk_providers import KlineCorrelationProvider as MainKlineCorrelationProvider

    repository = SimpleNamespace(
        get_open_positions=lambda: [SimpleNamespace(symbol="ETHUSDT", status="OPEN")]
    )

    def load(symbol):
        return [
            {
                "open_time": 1000 + index * 300_000,
                "close": float("nan") if index == 0 and symbol == "BTCUSDT" else 100.0 + index,
            }
            for index in range(10)
        ]

    provider = MainKlineCorrelationProvider(
        repository=repository, candle_loader=load, minimum_observations=10
    )
    assert provider.get_score("BTCUSDT") is None


def test_shadow_market_state_rejects_crossed_bid_ask_without_mutation():
    market = ShadowMarketState()
    with pytest.raises(ValueError, match="bid must not exceed ask"):
        market.update(
            "BTCUSDT", price=100.0, bid=101.0, ask=99.0,
            spread_percent=0.02, atr=2.0, volume_usdt=1000.0, ema100=90.0,
        )
    assert market.price == {}


def _core_execution_result(status, *, executed_quantity, average_price, commission=0.0):
    return SimpleNamespace(
        status=status,
        symbol="BTCUSDT",
        executed_quantity=executed_quantity,
        average_price=average_price,
        exchange_order_id="EX-1",
        client_order_id="TM-1",
        fees=SimpleNamespace(total=commission),
        message="",
        raw_response=None,
    )


def test_gateway_rejects_non_finite_or_overfilled_execution_result():
    request = TradeManagerExecutionRequest(
        symbol="BTCUSDT", side=ExecutionSide.BUY, quantity=1.0
    )
    invalid_results = [
        _core_execution_result(OrderStatus.FILLED, executed_quantity=float("nan"), average_price=100.0),
        _core_execution_result(OrderStatus.FILLED, executed_quantity=1.5, average_price=100.0),
        _core_execution_result(OrderStatus.FILLED, executed_quantity=1.0, average_price=float("inf")),
        _core_execution_result(OrderStatus.FILLED, executed_quantity=1.0, average_price=100.0, commission=float("nan")),
    ]
    for result in invalid_results:
        mapped = CoreExecutionGateway._map_result(request, result)
        assert mapped.success is False
        assert mapped.outcome is ExecutionOutcome.FAILED
        assert mapped.metadata["requires_reconciliation"] is True


def test_gateway_preserves_partial_fill_when_exchange_order_was_cancelled():
    request = TradeManagerExecutionRequest(
        symbol="BTCUSDT", side=ExecutionSide.BUY, quantity=1.0
    )
    result = _core_execution_result(
        OrderStatus.CANCELLED, executed_quantity=0.4, average_price=100.0, commission=0.04
    )
    mapped = CoreExecutionGateway._map_result(request, result)
    assert mapped.success is True
    assert mapped.outcome is ExecutionOutcome.PARTIAL
    assert mapped.executed_quantity == pytest.approx(0.4)
    assert mapped.commission == pytest.approx(0.04)


class _TimeoutAfterAdapterSubmission(ExecutionAdapter):
    def __init__(self):
        super().__init__("BINANCE")
        self.live_orders_enabled = True
        self.connected = False
        self.execute_calls = 0

    def connect(self):
        self.connected = True

    def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    def execute(self, request):
        self.execute_calls += 1
        # Simulates an order request accepted by the adapter followed by a
        # lost response / timeout. The engine cannot infer that no order exists.
        raise NetworkError("simulated response lost after submit", request.request_id)

    def cancel_order(self, symbol, order_id):
        return False

    def get_order(self, symbol, order_id):
        return {}


def test_execution_engine_never_retries_after_order_was_marked_submitted():
    adapter = _TimeoutAfterAdapterSubmission()
    profile = ExecutionProfile(
        profile_id="execution-engine-timeout-test",
        exchange="BINANCE",
        account_scope=AccountScope.BINANCE_LEAD_SPOT,
        account_ref="timeout-test-account",
        live_enabled=True,
    )
    connection = AccountConnection(
        connection_id="execution-engine-timeout-test",
        profile=profile,
        credential=CredentialReference("vault://test/execution-engine-timeout"),
        state=ConnectionState.READY,
    )
    engine = ExecutionEngine(
        adapter,
        execution_profile=profile,
        account_connection=connection,
    )
    engine.connect()
    request = ExecutionRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        quantity=1.0,
        retry_policy=RetryPolicy(
            enabled=True, max_retry=3, retry_delay=0.0,
            exponential_backoff=False, max_delay=0.0,
        ),
    )
    with pytest.raises(ExecutionError) as error:
        engine.execute_with_retry(request)
    assert error.value.code == "EXECUTION_OUTCOME_UNKNOWN"
    assert request.submitted is True
    assert adapter.execute_calls == 1


def test_gateway_does_not_mark_empty_filled_result_as_success():
    request = TradeManagerExecutionRequest(
        symbol="BTCUSDT", side=ExecutionSide.BUY, quantity=1.0
    )
    result = _core_execution_result(
        OrderStatus.FILLED, executed_quantity=0.0, average_price=0.0
    )
    mapped = CoreExecutionGateway._map_result(request, result)
    assert mapped.success is False
    assert mapped.outcome is ExecutionOutcome.FAILED
    assert mapped.metadata["requires_reconciliation"] is True


def test_protection_matcher_rejects_malformed_requested_tolerances():
    from core.binance_protection import BinanceSpotProtection

    assert BinanceSpotProtection.has_active_sell_protection([], quantity="NaN") is False
    assert BinanceSpotProtection.has_active_sell_protection([], stop_price="bad") is False


def test_validator_accepts_only_quote_sized_market_buy():
    request = ExecutionRequest(
        symbol="BTCUSDT", side=OrderSide.BUY, order_type=OrderType.MARKET,
        quantity=0.0, quote_quantity=25.0,
    )
    assert ExecutionValidator().validate(request).valid is True

    invalid_sell = ExecutionRequest(
        symbol="BTCUSDT", side=OrderSide.SELL, order_type=OrderType.MARKET,
        quantity=0.0, quote_quantity=25.0,
    )
    assert ExecutionValidator().validate(invalid_sell).valid is False

    invalid_limit = ExecutionRequest(
        symbol="BTCUSDT", side=OrderSide.BUY, order_type=OrderType.LIMIT,
        price=100.0, quantity=0.0, quote_quantity=25.0,
    )
    assert ExecutionValidator().validate(invalid_limit).valid is False


def test_binance_adapter_keeps_quote_sized_market_buy_and_reports_base_quantity():
    class FakeBinanceClient:
        def __init__(self):
            self.params = None

        def get_symbol_info(self, symbol):
            return {
                "symbol": symbol,
                "status": "TRADING",
                "filters": [
                    {
                        "filterType": "LOT_SIZE",
                        "minQty": "0.001",
                        "maxQty": "1000.000",
                        "stepSize": "0.001",
                    },
                    {
                        "filterType": "MIN_NOTIONAL",
                        "minNotional": "10.0",
                        "applyToMarket": True,
                        "avgPriceMins": 5,
                    },
                ],
            }

        def create_order(self, **kwargs):
            self.params = kwargs
            return {
                "orderId": 123,
                "status": "FILLED",
                "executedQty": "0.25",
                "price": "100",
                "cummulativeQuoteQty": "25",
            }

    client = FakeBinanceClient()
    adapter = BinanceExecutionAdapter(
        "placeholder", "placeholder", live_orders_enabled=True
    )
    adapter._client = client
    request = ExecutionRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=0.0,
        quote_quantity=25.0,
    )
    assert ExecutionValidator().validate(request).valid is True
    result = adapter.execute(request)
    assert float(client.params["quoteOrderQty"]) == pytest.approx(25.0)
    assert "quantity" not in client.params
    assert result.status is OrderStatus.FILLED
    assert result.requested_quantity == pytest.approx(0.25)
    assert result.executed_quantity == pytest.approx(0.25)
    assert result.remaining_quantity == pytest.approx(0.0)
