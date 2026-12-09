from __future__ import annotations

from abc import ABC, abstractmethod
import math
from typing import Any

from binance.client import Client
from binance.exceptions import (
    BinanceAPIException,
    BinanceRequestException,
)

from core.execution_models import (
    ExecutionRequest,
    ExecutionResult,
    OrderStatus,
    OrderType,
    OrderSide,
    OrderFees,
    SlippageInfo,
)

from core.execution_exceptions import (
    ExchangeConnectionError,
    ExchangeError,
    ExchangeRejectedOrderError,
)


# ==========================================================
# Base Execution Adapter
# ==========================================================

class ExecutionAdapter(ABC):
    """
    الواجهة المجردة لجميع الوسطاء.

    أي وسيط (Binance - Bybit - Paper ...)
    يجب أن يرث منها.
    """

    def __init__(
        self,
        exchange_name: str,
    ) -> None:

        self._exchange_name = exchange_name

    @property
    def exchange_name(self) -> str:

        return self._exchange_name

    # ======================================================
    # Connection
    # ======================================================

    @abstractmethod
    def connect(self) -> None:
        ...

    @abstractmethod
    def disconnect(self) -> None:
        ...

    @abstractmethod
    def is_connected(self) -> bool:
        ...

    # ======================================================
    # Trading
    # ======================================================

    @abstractmethod
    def execute(
        self,
        request: ExecutionRequest,
    ) -> ExecutionResult:
        ...

    @abstractmethod
    def cancel_order(
        self,
        symbol: str,
        order_id: str,
    ) -> bool:
        ...

    @abstractmethod
    def get_order(
        self,
        symbol: str,
        order_id: str,
    ) -> dict[str, Any]:
        ...


# ==========================================================
# Binance Spot Adapter
# ==========================================================

class BinanceExecutionAdapter(ExecutionAdapter):
    """
    تنفيذ أوامر Binance Spot.
    """

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        testnet: bool = False,
        live_orders_enabled: bool = False,
    ) -> None:

        super().__init__("BINANCE")

        self._api_key = api_key
        self._api_secret = api_secret
        self._testnet = testnet
        # Connecting and reading account state is permitted for reconciliation;
        # order mutations are disabled unless a separately reviewed live path
        # explicitly opts in.
        self.live_orders_enabled = bool(live_orders_enabled)

        self._client: Client | None = None

    # ======================================================
    # Connection
    # ======================================================

    def connect(self) -> None:

        try:

            self._client = Client(
                self._api_key,
                self._api_secret,
                testnet=self._testnet,
            )

            # اختبار الاتصال
            self._client.ping()

        except (
            BinanceAPIException,
            BinanceRequestException,
            Exception,
        ) as exc:

            raise ExchangeConnectionError(
                str(exc)
            ) from exc

    def disconnect(self) -> None:

        self._client = None

    def is_connected(self) -> bool:

        if self._client is None:
            return False

        try:

            self._client.ping()

            return True

        except Exception:

            return False

    # ======================================================
    # Internal Helpers
    # ======================================================

    def _require_client(self) -> Client:

        if self._client is None:

            raise ExchangeConnectionError(
                "Binance client is not connected."
            )

        return self._client

    @staticmethod
    def _safe_float(
        value: Any,
    ) -> float:

        if value in (None, ""):
            return 0.0

        try:
            result = float(value)
            return result if math.isfinite(result) else 0.0

        except (
            TypeError,
            ValueError,
            OverflowError,
        ):
            return 0.0

    def _convert_order_type(
        self,
        order_type: OrderType,
    ) -> str:

        mapping = {
            OrderType.MARKET: Client.ORDER_TYPE_MARKET,
            OrderType.LIMIT: Client.ORDER_TYPE_LIMIT,
        }

        try:
            return mapping[order_type]

        except KeyError as exc:

            raise ExchangeError(
                f"Unsupported order type: {order_type}"
            ) from exc

    def _convert_side(
        self,
        side: OrderSide,
    ) -> str:

        if side == OrderSide.BUY:
            return Client.SIDE_BUY
        if side == OrderSide.SELL:
            return Client.SIDE_SELL

        raise ExchangeError(f"Unsupported order side: {side!r}")

    def _convert_status(
        self,
        status: str,
    ) -> OrderStatus:

        mapping = {
            "NEW": OrderStatus.SUBMITTED,
            "PARTIALLY_FILLED": OrderStatus.PARTIALLY_FILLED,
            "FILLED": OrderStatus.FILLED,
            "CANCELED": OrderStatus.CANCELLED,
            "EXPIRED": OrderStatus.EXPIRED,
            "REJECTED": OrderStatus.REJECTED,
            "PENDING_CANCEL": OrderStatus.PENDING,
        }

        return mapping.get(
            status,
            OrderStatus.FAILED,
        )

    # ======================================================
    # Execute Order
    # ======================================================

    def execute(
        self,
        request: ExecutionRequest,
    ) -> ExecutionResult:

        if not self.live_orders_enabled:
            raise ExchangeError(
                "Binance live order submission is disabled; explicit authorization required."
            )

        try:
            quantity = float(request.quantity)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ExchangeError("Binance order quantity must be finite and non-negative") from exc
        if not math.isfinite(quantity) or quantity < 0:
            raise ExchangeError("Binance order quantity must be finite and non-negative")

        quote_quantity = None
        if quantity == 0:
            if request.side is not OrderSide.BUY or request.order_type is not OrderType.MARKET or request.quote_quantity is None:
                raise ExchangeError("Binance order requires a positive base quantity or a market-buy quote quantity")
            try:
                quote_quantity = float(request.quote_quantity)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ExchangeError("Binance quote quantity must be finite and positive") from exc
            if not math.isfinite(quote_quantity) or quote_quantity <= 0:
                raise ExchangeError("Binance quote quantity must be finite and positive")
        elif request.quote_quantity is not None:
            raise ExchangeError("Specify either base quantity or quote quantity, not both")

        if request.price is not None:
            try:
                price = float(request.price)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ExchangeError("Binance order price must be finite and positive") from exc
            if not math.isfinite(price) or price <= 0:
                raise ExchangeError("Binance order price must be finite and positive")
        if request.stop_price is not None:
            try:
                stop_price = float(request.stop_price)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ExchangeError("Binance stop price must be finite and positive") from exc
            if not math.isfinite(stop_price) or stop_price <= 0:
                raise ExchangeError("Binance stop price must be finite and positive")

        client = self._require_client()

        params: dict[str, Any] = {
            "symbol": request.symbol,
            "side": self._convert_side(request.side),
            "type": self._convert_order_type(request.order_type),
        }
        if quantity > 0:
            params["quantity"] = quantity
        else:
            params["quoteOrderQty"] = quote_quantity

        if request.order_type == OrderType.LIMIT:

            params["price"] = request.price

            params["timeInForce"] = (
                request.time_in_force.value
            )

        if request.client_order_id:

            params["newClientOrderId"] = (
                request.client_order_id
            )

        try:

            raw = client.create_order(
                **params
            )

        except BinanceAPIException as exc:

            raise ExchangeRejectedOrderError(
                str(exc),
                request.request_id,
            ) from exc

        except BinanceRequestException as exc:

            raise ExchangeConnectionError(
                str(exc),
            ) from exc

        except Exception as exc:

            raise ExchangeError(
                str(exc),
            ) from exc

        executed_qty = self._safe_float(
            raw.get("executedQty")
        )

        avg_price = self._safe_float(
            raw.get("price")
        )

        if avg_price == 0.0:

            cumulative = self._safe_float(
                raw.get("cummulativeQuoteQty")
            )

            if (
                cumulative > 0.0
                and executed_qty > 0.0
            ):

                avg_price = (
                    cumulative
                    /
                    executed_qty
                )

        requested_quantity = quantity
        if quote_quantity is not None:
            if executed_qty > 0 and avg_price > 0:
                requested_quantity = quote_quantity / avg_price
                if not math.isfinite(requested_quantity) or requested_quantity <= 0:
                    raise ExchangeError(
                        "Binance quote-order fill cannot be converted to a finite base quantity.",
                        request.request_id,
                    )
            else:
                requested_quantity = 0.0

        requested_price = (
            request.price
            if request.price is not None
            else avg_price
        )

        slippage = SlippageInfo(
            requested_price=requested_price,
            executed_price=avg_price,
            absolute_slippage=abs(
                avg_price - requested_price
            ),
            percent_slippage=(
                abs(avg_price - requested_price)
                / requested_price
                if requested_price > 0
                else 0.0
            ),
            accepted=True,
        )

        return ExecutionResult(
            request_id=request.request_id,
            client_order_id=request.client_order_id,
            exchange_order_id=str(
                raw.get("orderId", "")
            ),
            symbol=request.symbol,
            side=request.side,
            order_type=request.order_type,
            status=self._convert_status(
                raw.get("status", "")
            ),
            requested_price=request.price,
            requested_quantity=requested_quantity,
            executed_price=avg_price,
            executed_quantity=executed_qty,
            remaining_quantity=max(
                0.0,
                requested_quantity - executed_qty,
            ),
            average_price=avg_price,
            fees=OrderFees(),
            slippage=slippage,
            exchange=self.exchange_name,
            raw_response=raw,
        )

    # ======================================================
    # Cancel Order
    # ======================================================

    def cancel_order(
        self,
        symbol: str,
        order_id: str,
    ) -> bool:

        if not self.live_orders_enabled:
            raise ExchangeError(
                "Binance live order cancellation is disabled; explicit authorization required."
            )

        client = self._require_client()

        try:

            client.cancel_order(
                symbol=symbol,
                orderId=order_id,
            )

            return True

        except BinanceAPIException:

            return False

        except BinanceRequestException as exc:

            raise ExchangeConnectionError(
                str(exc)
            ) from exc

        except Exception as exc:

            raise ExchangeError(
                str(exc)
            ) from exc

    # ======================================================
    # Get Order
    # ======================================================

    def get_order(
        self,
        symbol: str,
        order_id: str,
    ) -> dict[str, Any]:

        client = self._require_client()

        try:

            return client.get_order(
                symbol=symbol,
                orderId=order_id,
            )

        except BinanceAPIException as exc:

            raise ExchangeRejectedOrderError(
                str(exc)
            ) from exc

        except BinanceRequestException as exc:

            raise ExchangeConnectionError(
                str(exc)
            ) from exc

        except Exception as exc:

            raise ExchangeError(
                str(exc)
            ) from exc

    # ======================================================
    # Read-only Account / Open Orders Snapshots
    # ======================================================

    def get_account_snapshot(self) -> dict[str, Any]:
        """Return authenticated Spot account state without modifying it."""
        client = self._require_client()

        try:
            return client.get_account()

        except BinanceAPIException as exc:
            raise ExchangeError(str(exc)) from exc

        except BinanceRequestException as exc:
            raise ExchangeConnectionError(str(exc)) from exc

        except Exception as exc:
            raise ExchangeError(str(exc)) from exc

    def get_open_orders_snapshot(self, symbol: str) -> list[dict[str, Any]]:
        """Return active Spot orders for one symbol without modifying it."""
        client = self._require_client()

        try:
            return list(client.get_open_orders(symbol=symbol.upper()))

        except BinanceAPIException as exc:
            raise ExchangeError(str(exc)) from exc

        except BinanceRequestException as exc:
            raise ExchangeConnectionError(str(exc)) from exc

        except Exception as exc:
            raise ExchangeError(str(exc)) from exc
