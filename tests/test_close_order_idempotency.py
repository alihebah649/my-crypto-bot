from __future__ import annotations

from trade_manager.calculator import PositionCalculator
from trade_manager.controller import PositionController
from trade_manager.integration_contracts import (
    ExecutionOutcome,
    ExecutionOutcomeRecord,
    ExecutionSide,
)
from trade_manager.models import Position, PositionSide, PositionStatus
from trade_manager.repository import PositionRepository
from trade_manager.risk_manager import PositionExitDecision, PositionExitReason


class TimeoutThenSuccessGateway:
    def __init__(self):
        self.calls = []
        self.attempt = 0

    def close_spot(self, *, symbol, quantity, client_order_id=None, execution_price=None):
        self.calls.append((symbol, quantity, client_order_id, execution_price))
        self.attempt += 1
        success = self.attempt > 1
        return ExecutionOutcomeRecord(
            success=success,
            outcome=ExecutionOutcome.SUCCESS if success else ExecutionOutcome.TIMEOUT,
            symbol=symbol,
            side=ExecutionSide.SELL,
            requested_quantity=quantity,
            executed_quantity=quantity if success else 0.0,
            average_price=execution_price or 99.0,
            commission=quantity * (execution_price or 99.0) * 0.001 if success else 0.0,
            client_order_id=client_order_id,
            message="filled" if success else "response timed out",
        )

    def submit(self, request):
        raise AssertionError("submit() is not used by a close-only test")

    def cancel(self, **kwargs):
        raise AssertionError("cancel() is not used by a close-only test")


def test_close_uses_distinct_stable_client_order_id_across_timeout_retry():
    repository = PositionRepository()
    gateway = TimeoutThenSuccessGateway()
    controller = PositionController(object(), repository, gateway)
    calculator = PositionCalculator()
    position = Position(
        position_id="close-idempotency-position",
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        status=PositionStatus.OPEN,
        quantity=1.0,
        entry_price=100.0,
        current_price=99.0,
        stop_loss=95.0,
        take_profit=None,
        client_order_id="ENTRY-CLIENT-ID",
    )
    repository.add(position)
    decision = PositionExitDecision(
        True,
        PositionExitReason.TRAILING_STOP,
        99.0,
        "idempotency regression",
    )

    first = controller.execute_exit_decision(position.position_id, decision, calculator)

    assert first is None
    assert position.exit_metadata["pending_close_client_order_id"] == gateway.calls[0][2]
    assert gateway.calls[0][2] != "ENTRY-CLIENT-ID"

    closed = controller.execute_exit_decision(position.position_id, decision, calculator)

    assert closed is position
    assert closed.status is PositionStatus.CLOSED
    assert len(gateway.calls) == 2
    assert gateway.calls[0][2] == gateway.calls[1][2]
    assert "pending_close_client_order_id" not in closed.exit_metadata
