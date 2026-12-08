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
        # Durable idempotency receipts are stored only for successful Paper
        # replica fills. They close the crash gap between account persistence
        # and the separate replica-position state file.
        self._replication_execution_receipts: dict[str, dict[str, Any]] = {}
        self._max_replication_execution_receipts = 10000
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

    def _replication_receipt_identity(
        self,
        request: ExecutionRequest,
        *,
        price: float,
        quantity: float,
    ) -> tuple[str, str] | None:
        metadata = getattr(getattr(request, "context", None), "metadata", None)
        if not isinstance(metadata, dict):
            return None
        intent_id = str(metadata.get("replication_intent_id") or "").strip()
        action = str(metadata.get("replication_action") or "").strip().upper()
        if not intent_id and not action:
            return None
        connection_id = str(metadata.get("replication_connection_id") or "").strip()
        client_order_id = str(getattr(request, "client_order_id", "") or "").strip()
        if not intent_id or action not in {"OPEN", "CLOSE"} or not connection_id:
            raise ValueError("replication execution identity metadata is incomplete")
        if not client_order_id:
            raise ValueError("replication execution requires a stable client_order_id")
        fingerprint_payload = {
            "intent_id": intent_id,
            "action": action,
            "connection_id": connection_id,
            "master_position_id": str(metadata.get("master_position_id") or "").strip(),
            "client_order_id": client_order_id,
            "symbol": str(request.symbol or "").strip().upper(),
            "side": getattr(request.side, "value", str(request.side)),
            "order_type": getattr(request.order_type, "value", str(request.order_type)),
            "price": price,
            "quantity": quantity,
            "stop_price": (
                None if request.stop_price is None else float(request.stop_price)
            ),
            "reduce_only": bool(request.reduce_only),
            "fee_rate": self.fee_rate,
        }
        encoded = json.dumps(
            fingerprint_payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        import hashlib
        return client_order_id, hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _serialize_replication_result(result: ExecutionResult) -> dict[str, Any]:
        return {
            "request_id": result.request_id,
            "client_order_id": result.client_order_id,
            "exchange_order_id": result.exchange_order_id,
            "symbol": result.symbol,
            "side": result.side.value,
            "order_type": result.order_type.value,
            "status": result.status.value,
            "requested_price": result.requested_price,
            "requested_quantity": result.requested_quantity,
            "executed_price": result.executed_price,
            "executed_quantity": result.executed_quantity,
            "remaining_quantity": result.remaining_quantity,
            "average_price": result.average_price,
            "fees": {
                "exchange_fee": result.fees.exchange_fee,
                "network_fee": result.fees.network_fee,
                "funding_fee": result.fees.funding_fee,
                "borrow_fee": result.fees.borrow_fee,
                "other_fee": result.fees.other_fee,
            },
            "slippage": {
                "requested_price": result.slippage.requested_price,
                "executed_price": result.slippage.executed_price,
                "absolute_slippage": result.slippage.absolute_slippage,
                "percent_slippage": result.slippage.percent_slippage,
                "accepted": result.slippage.accepted,
            },
            "message": result.message,
            "created_at": result.created_at.isoformat(),
            "submitted_at": result.submitted_at.isoformat() if result.submitted_at else None,
            "completed_at": result.completed_at.isoformat() if result.completed_at else None,
            "exchange": result.exchange,
            "raw_response": dict(result.raw_response or {}),
        }

    @staticmethod
    def _deserialize_replication_result(payload: dict[str, Any]) -> ExecutionResult:
        if not isinstance(payload, dict):
            raise ValueError("replication receipt result must be an object")
        fees_payload = payload.get("fees")
        slippage_payload = payload.get("slippage")
        if not isinstance(fees_payload, dict) or not isinstance(slippage_payload, dict):
            raise ValueError("replication receipt fees and slippage must be objects")
        numeric_values = [
            payload.get("requested_quantity", 0.0),
            payload.get("executed_price", 0.0),
            payload.get("executed_quantity", 0.0),
            payload.get("remaining_quantity", 0.0),
            payload.get("average_price", 0.0),
            *fees_payload.values(),
            *[
                value for key, value in slippage_payload.items()
                if key != "accepted"
            ],
        ]
        if payload.get("requested_price") is not None:
            numeric_values.append(payload["requested_price"])
        try:
            normalized = [float(value) for value in numeric_values]
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("replication receipt contains invalid numeric data") from exc
        if not all(math.isfinite(value) for value in normalized):
            raise ValueError("replication receipt contains non-finite numeric data")
        created_raw = payload.get("created_at")
        created_at = datetime.fromisoformat(str(created_raw))
        submitted_raw = payload.get("submitted_at")
        completed_raw = payload.get("completed_at")
        submitted_at = datetime.fromisoformat(str(submitted_raw)) if submitted_raw else None
        completed_at = datetime.fromisoformat(str(completed_raw)) if completed_raw else None
        raw_response = payload.get("raw_response") or {}
        if not isinstance(raw_response, dict):
            raise ValueError("replication receipt raw_response must be an object")
        return ExecutionResult(
            request_id=str(payload.get("request_id") or ""),
            client_order_id=str(payload.get("client_order_id") or ""),
            exchange_order_id=str(payload.get("exchange_order_id") or ""),
            symbol=str(payload.get("symbol") or "").upper(),
            side=OrderSide(str(payload.get("side"))),
            order_type=__import__("core.execution_models", fromlist=["OrderType"]).OrderType(
                str(payload.get("order_type"))
            ),
            status=OrderStatus(str(payload.get("status"))),
            requested_price=(
                None if payload.get("requested_price") is None
                else float(payload["requested_price"])
            ),
            requested_quantity=float(payload.get("requested_quantity", 0.0)),
            executed_price=float(payload.get("executed_price", 0.0)),
            executed_quantity=float(payload.get("executed_quantity", 0.0)),
            remaining_quantity=float(payload.get("remaining_quantity", 0.0)),
            average_price=float(payload.get("average_price", 0.0)),
            fees=OrderFees(**{key: float(value) for key, value in fees_payload.items()}),
            slippage=SlippageInfo(
                requested_price=float(slippage_payload.get("requested_price", 0.0)),
                executed_price=float(slippage_payload.get("executed_price", 0.0)),
                absolute_slippage=float(slippage_payload.get("absolute_slippage", 0.0)),
                percent_slippage=float(slippage_payload.get("percent_slippage", 0.0)),
                accepted=bool(slippage_payload.get("accepted", True)),
            ),
            message=str(payload.get("message") or ""),
            created_at=created_at,
            submitted_at=submitted_at,
            completed_at=completed_at,
            exchange=str(payload.get("exchange") or "PAPER"),
            raw_response=dict(raw_response),
        )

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

        replication_identity = self._replication_receipt_identity(
            request,
            price=price,
            quantity=quantity,
        )
        receipt_client_order_id = None
        if replication_identity is not None:
            receipt_client_order_id, fingerprint = replication_identity
            prior_receipt = self._replication_execution_receipts.get(
                receipt_client_order_id
            )
            if prior_receipt is not None:
                if prior_receipt.get("fingerprint") != fingerprint:
                    raise ValueError(
                        "replication client_order_id was reused with different order parameters"
                    )
                restored_result = self._deserialize_replication_result(
                    prior_receipt.get("result")
                )
                if restored_result.status not in {
                    OrderStatus.FILLED,
                    OrderStatus.PARTIALLY_FILLED,
                }:
                    raise ValueError("replication receipt is not a successful fill")
                self.orders[restored_result.exchange_order_id] = restored_result
                return restored_result
            if (
                len(self._replication_execution_receipts)
                >= self._max_replication_execution_receipts
            ):
                raise RuntimeError(
                    "Paper replication receipt capacity reached; refusing new replica execution"
                )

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
            if replication_identity is not None and receipt_client_order_id is not None:
                self._replication_execution_receipts[receipt_client_order_id] = {
                    "fingerprint": replication_identity[1],
                    "result": self._serialize_replication_result(result),
                }
            self._persist_state()
            return result
        except Exception:
            # A local persistence failure means the simulated fill is not
            # committed. Roll back both the account mutation and the in-memory
            # order plus its durable idempotency receipt.
            self.balance.cash = previous_cash
            if asset_existed:
                self.balance.assets[symbol] = previous_asset_quantity
            else:
                self.balance.assets.pop(symbol, None)
            if order_id is not None:
                self.orders.pop(order_id, None)
            if receipt_client_order_id is not None:
                self._replication_execution_receipts.pop(
                    receipt_client_order_id,
                    None,
                )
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
            "replication_execution_receipts": {
                str(client_order_id): {
                    "fingerprint": str(receipt["fingerprint"]),
                    "result": dict(receipt["result"]),
                }
                for client_order_id, receipt in self._replication_execution_receipts.items()
            },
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
        raw_receipts = payload.get("replication_execution_receipts", {})
        if not isinstance(raw_receipts, dict):
            raise ValueError("persisted replication execution receipts must be an object")
        if len(raw_receipts) > self._max_replication_execution_receipts:
            raise ValueError("persisted replication execution receipt capacity exceeded")
        receipts: dict[str, dict[str, Any]] = {}
        for raw_client_order_id, raw_receipt in raw_receipts.items():
            client_order_id = str(raw_client_order_id or "").strip()
            if not client_order_id or not isinstance(raw_receipt, dict):
                raise ValueError("persisted replication receipt identity is invalid")
            fingerprint = raw_receipt.get("fingerprint")
            if (
                not isinstance(fingerprint, str)
                or len(fingerprint) != 64
                or any(ch not in "0123456789abcdef" for ch in fingerprint.lower())
            ):
                raise ValueError("persisted replication receipt fingerprint is invalid")
            result_payload = raw_receipt.get("result")
            result = self._deserialize_replication_result(result_payload)
            if (
                result.client_order_id != client_order_id
                or result.status not in {OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED}
                or result.exchange != "PAPER"
            ):
                raise ValueError("persisted replication receipt result identity is invalid")
            receipts[client_order_id] = {
                "fingerprint": fingerprint.lower(),
                "result": self._serialize_replication_result(result),
            }
        self.balance = PaperBalance(cash=cash, reserved=reserved, assets=assets)
        self.market_prices = prices
        self._replication_execution_receipts = receipts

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
