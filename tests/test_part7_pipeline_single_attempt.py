from __future__ import annotations

from trade_manager.integration_contracts import ExecutionSide
from trade_manager.part7_execution import (
    ExecutionOrder,
    ExecutionRequestBuilder,
    ExecutionResponse,
    ExecutionErrorHandler,
    OrderSide,
    OrderType,
    TradeManagerExecutionPipeline,
)


class TimeoutGateway:
    def __init__(self):
        self.calls = []

    def submit(self, request):
        self.calls.append(request)
        raise TimeoutError("gateway response timed out")

    def close_spot(self, **kwargs):
        raise AssertionError("close_spot is not used in this test")

    def cancel(self, **kwargs):
        raise AssertionError("cancel is not used in this test")


def test_part7_pipeline_does_not_retry_ambiguous_timeout_submission():
    gateway = TimeoutGateway()
    pipeline = TradeManagerExecutionPipeline(
        gateway,
        error_handler=ExecutionErrorHandler(retry_limit=3, retry_delay=0.0),
    )
    order = ExecutionOrder(
        order_id="ORD-TEST-1",
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=0.01,
        client_order_id="STABLE-CLIENT-ID",
    )

    response = pipeline.execute(order)

    assert len(gateway.calls) == 1
    assert gateway.calls[0].client_order_id == "STABLE-CLIENT-ID"
    assert response.result is None
    assert response.error is not None
    assert response.error.code == "TIMEOUT"
