"""Safe paper-trading execution adapter for Shadow Trading Bot."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
import tempfile
from typing import Any, Optional
from uuid import uuid4

from core.execution_adapter import ExecutionAdapter
from core.execution_models import (
    ExecutionRequest,
    ExecutionResult,
    ExecutionSource,
    OrderFees,
    OrderSide,
    OrderStatus,
    RejectReason,
    SlippageInfo,
)
from core.models import TradeType


@dataclass(slots=True)
class PaperBalance:
    cash: float
    reserved: float = 0.0
    assets: dict[str, float] = field(default_factory=dict)


class PaperExecutionAdapter(ExecutionAdapter):
    """Exchange-free execution adapter used only for paper trading.

    ``state_path`` persists cash, owned assets and market prices so a restart
    cannot silently recreate an empty paper account. Orders are intentionally
    not restored because paper orders are filled/rejected synchronously and
    there are no pending exchange orders to reconstruct.
    """

    def __init__(self, initial_cash: float = 1000.0, fee_rate: float = 0.001,
                 state_path: Optional[str] = None) -> None:
        super().__init__("PAPER")
        try:
            normalized_cash = float(initial_cash)
            normalized_fee_rate = float(fee_rate)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("initial_cash and fee_rate must be finite numbers") from exc
        if not math.isfinite(normalized_cash) or normalized_cash < 0:
            raise ValueError("initial_cash must be a finite non-negative number")
        if not math.isfinite(normalized_fee_rate) or normalized_fee_rate < 0:
            raise ValueError("fee_rate must be a finite non-negative number")
        self.fee_rate = normalized_fee_rate
        self.balance = PaperBalance(cash=normalized_cash)
        self.orders: dict[str, ExecutionResult] = {}
        self.market_prices: dict[str, float] = {}
        self.state_path = state_path
        self._connected = False
        if self.state_path:
            self._load_state()

    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def set_market_price(self, symbol: str, price: float) -> None:
        try:
            price = float(price)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("market price must be finite and positive") from exc
        if not math.isfinite(price) or price <= 0:
            raise ValueError("market price must be finite and positive")
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise ValueError("market-data symbol must not be empty")
        existed = normalized_symbol in self.market_prices
        previous = self.market_prices.get(normalized_symbol)
        self.market_prices[normalized_symbol] = price
        try:
            self._persist_state()
        except Exception:
            if existed:
                self.market_prices[normalized_symbol] = previous
            else:
                self.market_prices.pop(normalized_symbol, None)
            raise

    def get_market_price(self, symbol: str) -> float:
        try:
            return self.market_prices[symbol.upper()]
        except KeyError as exc:
            raise ValueError(f"No paper market price for {symbol}") from exc

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        symbol = request.symbol.upper()
        price = request.price if request.price is not None else self.get_market_price(symbol)
        try:
            quantity = float(request.quantity)
            price = float(price)
        except (TypeError, ValueError, OverflowError):
            return self._rejected(request, RejectReason.INVALID_PRICE)

        if not math.isfinite(quantity) or quantity <= 0:
            return self._rejected(request, RejectReason.INVALID_QUANTITY)
        if not math.isfinite(price) or price <= 0:
            return self._rejected(request, RejectReason.INVALID_PRICE)

        gross = price * quantity
        fee = gross * self.fee_rate
        if not math.isfinite(gross) or not math.isfinite(fee):
            return self._rejected(request, RejectReason.INVALID_PRICE)

        previous_cash = float(self.balance.cash)
        asset_existed = symbol in self.balance.assets
        previous_asset_quantity = self.balance.assets.get(symbol, 0.0)

        if request.side == OrderSide.BUY:
            total_cost = gross + fee
            next_cash = previous_cash - total_cost
            next_asset_quantity = previous_asset_quantity + quantity
            if not all(math.isfinite(value) for value in (total_cost, next_cash, next_asset_quantity)):
                return self._rejected(request, RejectReason.INVALID_PRICE)
            if total_cost > previous_cash + 1e-12:
                return self._rejected(request, RejectReason.INSUFFICIENT_BALANCE)
            self.balance.cash = next_cash
            self.balance.assets[symbol] = next_asset_quantity
        elif request.side == OrderSide.SELL:
            if quantity > previous_asset_quantity + 1e-12:
                return self._rejected(request, RejectReason.INSUFFICIENT_BALANCE)
            next_asset_quantity = max(0.0, previous_asset_quantity - quantity)
            net_proceeds = gross - fee
            next_cash = previous_cash + net_proceeds
            if not all(math.isfinite(value) for value in (next_asset_quantity, net_proceeds, next_cash)):
                return self._rejected(request, RejectReason.INVALID_PRICE)
            self.balance.assets[symbol] = next_asset_quantity
            self.balance.cash = next_cash
        else:
            return self._rejected(request, RejectReason.UNKNOWN)

        order_id: str | None = None
        try:
            cash_after = float(self.balance.cash)
            now = datetime.now(timezone.utc)
            trade_type = request.context.metadata.get("trade_type", TradeType.SCALPING_SWING.value)
            order_id = f"PAPER-{uuid4().hex[:16]}"
            result = ExecutionResult(
                request_id=request.request_id,
                client_order_id=request.client_order_id,
                exchange_order_id=order_id,
                symbol=symbol,
                side=request.side,
                order_type=request.order_type,
                status=OrderStatus.FILLED,
                requested_price=price,
                requested_quantity=quantity,
                executed_price=price,
                executed_quantity=quantity,
                remaining_quantity=0.0,
                average_price=price,
                fees=OrderFees(exchange_fee=fee),
                slippage=SlippageInfo(requested_price=price, executed_price=price),
                message=f"Paper execution: {trade_type}",
                created_at=now,
                submitted_at=now,
                completed_at=now,
                exchange=self.exchange_name,
                raw_response={
                    "source": ExecutionSource.PAPER.value,
                    "trade_type": trade_type,
                    # Snapshot the balance at the exact execution boundary. This
                    # prevents delayed SELL notifications from all showing the
                    # final cash balance after several later executions.
                    "paper_cash_after": cash_after,
                },
            )
            self.orders[order_id] = result
            self._persist_state()
            return result
        except Exception:
            # A local persistence failure means the simulated fill is not
            # committed. Roll back both the account mutation and the in-memory
            # order so the gateway cannot report a failed fill that still owns
            # or sold Paper assets.
            self.balance.cash = previous_cash
            if asset_existed:
                self.balance.assets[symbol] = previous_asset_quantity
            else:
                self.balance.assets.pop(symbol, None)
            if order_id is not None:
                self.orders.pop(order_id, None)
            raise

    def cancel_order(self, symbol: str, order_id: str) -> bool:
        result = self.orders.get(order_id)
        if result is None or result.symbol != symbol.upper():
            return False
        return result.status in (OrderStatus.CREATED, OrderStatus.PENDING, OrderStatus.SUBMITTED)

    def get_order(self, symbol: str, order_id: str) -> dict[str, Any]:
        result = self.orders.get(order_id)
        if result is None or result.symbol != symbol.upper():
            return {}
        return {
            "orderId": result.exchange_order_id,
            "clientOrderId": result.client_order_id,
            "symbol": result.symbol,
            "side": result.side.value,
            "status": result.status.value,
            "price": result.executed_price,
            "executedQty": result.executed_quantity,
            "source": ExecutionSource.PAPER.value,
        }

    def _rejected(self, request: ExecutionRequest, reason: RejectReason) -> ExecutionResult:
        now = datetime.now(timezone.utc)
        result = ExecutionResult(
            request_id=request.request_id,
            client_order_id=request.client_order_id,
            symbol=request.symbol.upper(),
            side=request.side,
            order_type=request.order_type,
            status=OrderStatus.REJECTED,
            requested_price=request.price,
            requested_quantity=request.quantity,
            reject_reason=reason,
            message=f"Paper order rejected: {reason.value}",
            created_at=now,
            completed_at=now,
            exchange=self.exchange_name,
            raw_response={"source": ExecutionSource.PAPER.value},
        )
        rejected_id = f"REJECTED-{uuid4().hex[:16]}"
        self.orders[rejected_id] = result
        try:
            self._persist_state()
        except Exception:
            self.orders.pop(rejected_id, None)
            raise
        return result

    def snapshot(self) -> dict[str, Any]:
        return {
            "source": ExecutionSource.PAPER.value,
            "cash": self.balance.cash,
            "reserved": self.balance.reserved,
            "assets": dict(self.balance.assets),
            "orders": len(self.orders),
            "fee_rate": self.fee_rate,
            "market_prices": dict(self.market_prices),
        }

    def export_snapshot(self) -> dict[str, Any]:
        """Return the durable Paper account state without transient order objects."""
        return {
            "version": 1,
            "cash": float(self.balance.cash),
            "reserved": float(self.balance.reserved),
            "assets": {str(k): float(v) for k, v in self.balance.assets.items()},
            "market_prices": {str(k): float(v) for k, v in self.market_prices.items()},
            "fee_rate": float(self.fee_rate),
        }

    def restore_snapshot(self, payload: dict[str, Any]) -> None:
        """Restore a validated account snapshot from a durable external store."""
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError("unsupported paper state version")
        persisted_fee_rate = payload.get("fee_rate")
        if persisted_fee_rate is not None:
            persisted_fee_rate = float(persisted_fee_rate)
            if not math.isfinite(persisted_fee_rate):
                raise ValueError("persisted fee_rate must be finite")
            if abs(persisted_fee_rate - self.fee_rate) > 1e-12:
                raise ValueError("persisted fee_rate differs from configured fee_rate")
        cash = float(payload["cash"])
        reserved = float(payload.get("reserved", 0.0))

        raw_assets = payload.get("assets", {})
        raw_prices = payload.get("market_prices", {})
        if not isinstance(raw_assets, dict) or not isinstance(raw_prices, dict):
            raise ValueError("persisted Paper assets and market prices must be objects")

        assets: dict[str, float] = {}
        for raw_symbol, raw_quantity in raw_assets.items():
            symbol = str(raw_symbol or "").strip().upper()
            if not symbol or symbol in assets:
                raise ValueError("persisted Paper assets contain an empty or duplicate normalized symbol")
            assets[symbol] = float(raw_quantity)

        prices: dict[str, float] = {}
        for raw_symbol, raw_price in raw_prices.items():
            symbol = str(raw_symbol or "").strip().upper()
            if not symbol or symbol in prices:
                raise ValueError("persisted Paper market prices contain an empty or duplicate normalized symbol")
            prices[symbol] = float(raw_price)

        numeric_values = [cash, reserved, *assets.values(), *prices.values(), self.fee_rate]
        if not all(math.isfinite(value) for value in numeric_values):
            raise ValueError("persisted Paper balances and prices must be finite")
        if cash < -1e-9 or reserved < -1e-9 or any(v < -1e-9 for v in assets.values()):
            raise ValueError("persisted Paper balances cannot be negative")
        if any(v <= 0.0 for v in prices.values()):
            raise ValueError("persisted market prices must be positive")
        self.balance = PaperBalance(cash=cash, reserved=reserved, assets=assets)
        self.market_prices = prices

    def _persist_state(self) -> None:
        if not self.state_path:
            return
        directory = os.path.dirname(os.path.abspath(self.state_path))
        os.makedirs(directory, exist_ok=True)
        payload = self.export_snapshot()
        fd, temp_path = tempfile.mkstemp(prefix="paper-state-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.state_path)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    def _load_state(self) -> None:
        if not self.state_path:
            return
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            self.restore_snapshot(payload)
        except Exception as exc:
            raise RuntimeError(f"Unable to restore PaperExecutionAdapter: {exc}") from exc
