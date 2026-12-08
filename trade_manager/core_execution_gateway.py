"""Bridge the core execution engine into the Trade Manager contract.

This adapter is intentionally thin: Trade Manager owns the lifecycle contract,
while ``core.execution_adapter.ExecutionAdapter`` remains the only execution
implementation. It supports paper and live adapters without duplicating order
logic inside Trade Manager.
"""
from __future__ import annotations

import math
from typing import Any
from uuid import uuid4

from core.execution_adapter import ExecutionAdapter
from core.execution_profile import ExecutionProfile
from core.account_connection import AccountConnection, ConnectionState
from core.paper_execution_adapter import PaperExecutionAdapter
from core.execution_models import (
    ExecutionContext,
    ExecutionRequest as CoreExecutionRequest,
    ExecutionSource,
    OrderSide,
    OrderStatus,
    OrderType,
)

from .integration_contracts import (
    ExecutionGateway,
    ExecutionOutcome,
    ExecutionOutcomeRecord,
    ExecutionRequest,
    ExecutionSide,
)


class CoreExecutionGateway(ExecutionGateway):
    """Adapter from Trade Manager execution requests to the core adapter."""

    def __init__(
        self,
        adapter: ExecutionAdapter,
        *,
        source: ExecutionSource | None = None,
        execution_profile: ExecutionProfile | None = None,
        account_connection: AccountConnection | None = None,
    ) -> None:
        self.adapter = adapter
        try:
            self.source = ExecutionSource(source or ExecutionSource.PAPER)
        except ValueError as exc:
            raise ValueError("unsupported execution source") from exc
        self.execution_profile = execution_profile or ExecutionProfile.paper()
        self.account_connection = account_connection

        if self.source is ExecutionSource.PAPER:
            if not self.execution_profile.is_paper or self.execution_profile.live_enabled:
                raise ValueError("Paper execution requires a non-live Paper profile")
            if type(adapter) is not PaperExecutionAdapter:
                raise ValueError("Paper execution requires the concrete PaperExecutionAdapter")
            if account_connection is not None and (
                account_connection.profile != self.execution_profile
                or account_connection.state is not ConnectionState.READY
                or account_connection.credential is not None
            ):
                raise ValueError("Paper execution connection must be ready and credential-free")
        elif self.source is ExecutionSource.LIVE:
            if self.execution_profile.is_paper or not self.execution_profile.live_enabled:
                raise ValueError("Live execution requires an explicitly live-enabled non-Paper profile")
            if account_connection is None:
                raise ValueError("Live execution requires an explicit AccountConnection")
            if account_connection.profile != self.execution_profile:
                raise ValueError("Live execution profile must match AccountConnection")
            if account_connection.state is not ConnectionState.READY:
                raise ValueError("Live execution requires an AccountConnection in READY state")
            if account_connection.credential is None:
                raise ValueError("Live execution requires an opaque credential reference")
            adapter_exchange = str(getattr(adapter, "exchange_name", "")).upper()
            if not adapter_exchange or adapter_exchange != self.execution_profile.exchange.upper():
                raise ValueError("Live execution adapter exchange does not match the execution profile")
            if isinstance(adapter, PaperExecutionAdapter):
                raise ValueError("Live execution cannot use PaperExecutionAdapter")
            if getattr(adapter, "live_orders_enabled", False) is not True:
                raise ValueError("Live execution adapter must explicitly enable live order mutations")
        else:
            raise ValueError("CoreExecutionGateway does not support BACKTEST execution")

    def submit(self, request: ExecutionRequest) -> ExecutionOutcomeRecord:
        normalized_price = None
        normalized_stop_price = None
        try:
            quantity = float(request.quantity)
        except (TypeError, ValueError, OverflowError):
            return self._failed(request, ExecutionOutcome.REJECTED, "quantity must be finite and positive")
        if not math.isfinite(quantity) or quantity <= 0:
            return self._failed(request, ExecutionOutcome.REJECTED, "quantity must be finite and positive")
        if request.price is not None:
            try:
                price = float(request.price)
            except (TypeError, ValueError, OverflowError):
                return self._failed(request, ExecutionOutcome.REJECTED, "price must be finite and positive")
            if not math.isfinite(price) or price <= 0:
                return self._failed(request, ExecutionOutcome.REJECTED, "price must be finite and positive")
            normalized_price = price
        if request.stop_price is not None:
            try:
                stop_price = float(request.stop_price)
            except (TypeError, ValueError, OverflowError):
                return self._failed(request, ExecutionOutcome.REJECTED, "stop price must be finite and positive")
            if not math.isfinite(stop_price) or stop_price <= 0:
                return self._failed(request, ExecutionOutcome.REJECTED, "stop price must be finite and positive")
            normalized_stop_price = stop_price

        try:
            core_request = CoreExecutionRequest(
                symbol=request.symbol.upper(),
                side=OrderSide(request.side.value),
                order_type=OrderType(request.order_type.upper()),
                price=normalized_price,
                stop_price=normalized_stop_price,
                quantity=quantity,
                client_order_id=request.client_order_id or f"TM-{uuid4().hex[:16]}",
                request_id=f"TM-REQ-{uuid4().hex[:16]}",
                context=ExecutionContext(
                    exchange_name=getattr(self.adapter, "exchange_name", ""),
                    source=self.source,
                    metadata={
                        **self.execution_profile.to_metadata(),
                        **dict(request.metadata),
                    },
                ),
            )
            result = self.adapter.execute(core_request)
            return self._map_result(request, result)
        except Exception as exc:
            return self._failed(request, ExecutionOutcome.FAILED, str(exc))

    def cancel(
        self,
        *,
        symbol: str,
        exchange_order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExecutionOutcomeRecord:
        order_id = exchange_order_id or client_order_id
        if not order_id:
            return ExecutionOutcomeRecord(
                success=False,
                outcome=ExecutionOutcome.REJECTED,
                symbol=symbol.upper(),
                side=ExecutionSide.SELL,
                requested_quantity=0.0,
                executed_quantity=0.0,
                average_price=0.0,
                message="cancel requires an exchange or client order id",
            )
        try:
            cancelled = self.adapter.cancel_order(symbol.upper(), order_id)
            return ExecutionOutcomeRecord(
                success=bool(cancelled),
                outcome=ExecutionOutcome.CANCELLED if cancelled else ExecutionOutcome.FAILED,
                symbol=symbol.upper(),
                side=ExecutionSide.SELL,
                requested_quantity=0.0,
                executed_quantity=0.0,
                average_price=0.0,
                exchange_order_id=exchange_order_id,
                client_order_id=client_order_id,
                message="order cancelled" if cancelled else "order could not be cancelled",
            )
        except Exception as exc:
            return ExecutionOutcomeRecord(
                success=False,
                outcome=ExecutionOutcome.FAILED,
                symbol=symbol.upper(),
                side=ExecutionSide.SELL,
                requested_quantity=0.0,
                executed_quantity=0.0,
                average_price=0.0,
                exchange_order_id=exchange_order_id,
                client_order_id=client_order_id,
                message=str(exc),
            )

    def close_spot(
        self,
        *,
        symbol: str,
        quantity: float,
        client_order_id: str | None = None,
        execution_price: float | None = None,
    ) -> ExecutionOutcomeRecord:
        # ``execution_price`` is used only for deterministic Paper fills. Live
        # execution keeps the MARKET order price unset so the exchange remains
        # authoritative for the actual fill price.
        price = execution_price if self.source is ExecutionSource.PAPER else None
        try:
            normalized_quantity = float(quantity)
        except (TypeError, ValueError, OverflowError):
            return ExecutionOutcomeRecord(
                success=False, outcome=ExecutionOutcome.REJECTED, symbol=symbol.upper(),
                side=ExecutionSide.SELL, requested_quantity=0.0, executed_quantity=0.0,
                average_price=0.0, message="close quantity must be finite and positive",
            )
        if not math.isfinite(normalized_quantity) or normalized_quantity <= 0:
            return ExecutionOutcomeRecord(
                success=False, outcome=ExecutionOutcome.REJECTED, symbol=symbol.upper(),
                side=ExecutionSide.SELL, requested_quantity=normalized_quantity, executed_quantity=0.0,
                average_price=0.0, message="close quantity must be finite and positive",
            )
        return self.submit(
            ExecutionRequest(
                symbol=symbol,
                side=ExecutionSide.SELL,
                quantity=quantity,
                order_type="MARKET",
                price=price,
                client_order_id=client_order_id,
                metadata={
                    "trade_manager_action": "SPOT_CLOSE",
                    "paper_protected_execution": price is not None,
                },
            )
        )

    @staticmethod
    def _map_result(request: ExecutionRequest, result: Any) -> ExecutionOutcomeRecord:
        status = getattr(result, "status", None)
        status_value = getattr(status, "value", str(status))
        if status_value == OrderStatus.FILLED.value:
            outcome = ExecutionOutcome.SUCCESS
        elif status_value == OrderStatus.PARTIALLY_FILLED.value:
            outcome = ExecutionOutcome.PARTIAL
        elif status_value == OrderStatus.REJECTED.value:
            outcome = ExecutionOutcome.REJECTED
        elif status_value == OrderStatus.CANCELLED.value:
            outcome = ExecutionOutcome.CANCELLED
        else:
            outcome = ExecutionOutcome.FAILED

        exchange_order_id = getattr(result, "exchange_order_id", None)
        client_order_id = getattr(result, "client_order_id", None)
        try:
            executed_quantity = float(getattr(result, "executed_quantity", 0.0) or 0.0)
            average_price = float(getattr(result, "average_price", 0.0) or 0.0)
            fees = float(getattr(getattr(result, "fees", None), "total", 0.0) or 0.0)
            requested_quantity = float(request.quantity)
        except (TypeError, ValueError, OverflowError):
            executed_quantity = average_price = fees = 0.0
            requested_quantity = float(request.quantity)

        numeric_valid = all(math.isfinite(value) for value in (
            executed_quantity, average_price, fees, requested_quantity
        ))
        fill_valid = (
            numeric_valid
            and executed_quantity >= 0
            and average_price >= 0
            and fees >= 0
            and executed_quantity <= requested_quantity + max(1e-12, requested_quantity * 1e-9)
            and (
                (executed_quantity == 0 and outcome not in (ExecutionOutcome.SUCCESS, ExecutionOutcome.PARTIAL))
                or (executed_quantity > 0 and average_price > 0)
            )
        )
        if not fill_valid:
            return ExecutionOutcomeRecord(
                success=False,
                outcome=ExecutionOutcome.FAILED,
                symbol=str(getattr(result, "symbol", request.symbol)).upper(),
                side=request.side,
                requested_quantity=requested_quantity,
                executed_quantity=0.0,
                average_price=0.0,
                exchange_order_id=exchange_order_id,
                client_order_id=client_order_id,
                message="Execution response contained invalid fill quantity, price or commission; reconciliation required",
                metadata={
                    "core_status": status_value,
                    "requires_reconciliation": True,
                    "invalid_execution_response": True,
                },
            )

        metadata = {"core_status": status_value}
        raw_response = getattr(result, "raw_response", None)
        if isinstance(raw_response, dict):
            if "paper_cash_after" in raw_response:
                try:
                    cash_after = float(raw_response["paper_cash_after"])
                except (TypeError, ValueError, OverflowError):
                    cash_after = float("nan")
                if not math.isfinite(cash_after):
                    return ExecutionOutcomeRecord(
                        success=False,
                        outcome=ExecutionOutcome.FAILED,
                        symbol=str(getattr(result, "symbol", request.symbol)).upper(),
                        side=request.side,
                        requested_quantity=requested_quantity,
                        executed_quantity=0.0,
                        average_price=0.0,
                        exchange_order_id=exchange_order_id,
                        client_order_id=client_order_id,
                        message="Paper execution response contained invalid cash balance",
                        metadata={"core_status": status_value, "requires_reconciliation": True},
                    )
                metadata["paper_cash_after"] = cash_after
            if "source" in raw_response:
                metadata["source"] = raw_response["source"]

        if executed_quantity > 0 and outcome not in (ExecutionOutcome.SUCCESS, ExecutionOutcome.PARTIAL):
            outcome = ExecutionOutcome.PARTIAL

        return ExecutionOutcomeRecord(
            success=(
                outcome in (ExecutionOutcome.SUCCESS, ExecutionOutcome.PARTIAL)
                and executed_quantity > 0 and average_price > 0
            ),
            outcome=outcome,
            symbol=str(getattr(result, "symbol", request.symbol)).upper(),
            side=request.side,
            requested_quantity=requested_quantity,
            executed_quantity=executed_quantity,
            average_price=average_price,
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
            commission=fees,
            message=str(getattr(result, "message", "")),
            metadata=metadata,
        )

    @staticmethod
    def _failed(request: ExecutionRequest, outcome: ExecutionOutcome, message: str) -> ExecutionOutcomeRecord:
        return ExecutionOutcomeRecord(
            success=False,
            outcome=outcome,
            symbol=request.symbol.upper(),
            side=request.side,
            requested_quantity=request.quantity,
            executed_quantity=0.0,
            average_price=0.0,
            client_order_id=request.client_order_id,
            message=message,
        )
