from __future__ import annotations

from abc import ABC, abstractmethod
import math
import time
from decimal import Decimal, InvalidOperation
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
        self._symbol_info_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._symbol_info_cache_ttl_seconds = 900.0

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

    def _get_symbol_info(self, client: Client, symbol: str) -> dict[str, Any]:
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise ExchangeError("Binance symbol is required for exchange-filter validation")
        now = time.monotonic()
        cached = self._symbol_info_cache.get(normalized_symbol)
        if cached is not None and now - cached[0] < self._symbol_info_cache_ttl_seconds:
            return cached[1]
        try:
            info = client.get_symbol_info(normalized_symbol)
        except Exception as exc:
            raise ExchangeError(
                f"Unable to load Binance trading filters for {normalized_symbol}; order rejected."
            ) from exc
        if not isinstance(info, dict) or info.get("status") != "TRADING":
            raise ExchangeError(
                f"Binance symbol {normalized_symbol} is missing or not in TRADING status."
            )
        raw_filters = info.get("filters")
        if not isinstance(raw_filters, list) or not raw_filters:
            raise ExchangeError(
                f"Binance symbol {normalized_symbol} has no usable exchange filters."
            )
        self._symbol_info_cache[normalized_symbol] = (now, info)
        return info

    @staticmethod
    def _filter_decimal(raw_value: Any, *, label: str) -> Decimal:
        try:
            value = Decimal(str(raw_value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ExchangeError(f"Invalid Binance {label} filter value.") from exc
        if not value.is_finite() or value < 0:
            raise ExchangeError(f"Invalid Binance {label} filter value.")
        return value

    @staticmethod
    def _require_step_multiple(value: Decimal, step: Decimal, *, label: str) -> None:
        if step > 0 and value % step != 0:
            raise ExchangeError(
                f"{label} does not match Binance step/tick size ({step})."
            )

    def _validate_binance_symbol_filters(
        self,
        client: Client,
        request: ExecutionRequest,
        *,
        quantity: Decimal,
        quote_quantity: Decimal | None,
        price: Decimal | None,
    ) -> None:
        info = self._get_symbol_info(client, request.symbol)
        filters = {
            item.get("filterType"): item
            for item in info["filters"]
            if isinstance(item, dict) and item.get("filterType")
        }

        if quantity > 0:
            lot_filter_names = ["LOT_SIZE"]
            if request.order_type is OrderType.MARKET and "MARKET_LOT_SIZE" in filters:
                lot_filter_names.append("MARKET_LOT_SIZE")
            for filter_name in lot_filter_names:
                rule = filters.get(filter_name)
                if rule is None:
                    raise ExchangeError(
                        f"Binance {request.symbol} is missing required {filter_name} filter."
                    )
                minimum = self._filter_decimal(rule.get("minQty", "0"), label=f"{filter_name}.minQty")
                maximum = self._filter_decimal(rule.get("maxQty", "0"), label=f"{filter_name}.maxQty")
                step = self._filter_decimal(rule.get("stepSize", "0"), label=f"{filter_name}.stepSize")
                if minimum > 0 and quantity < minimum:
                    raise ExchangeError(f"Quantity is below Binance {filter_name} minimum ({minimum}).")
                if maximum > 0 and quantity > maximum:
                    raise ExchangeError(f"Quantity exceeds Binance {filter_name} maximum ({maximum}).")
                self._require_step_multiple(quantity, step, label="Quantity")

        if request.order_type is OrderType.LIMIT:
            rule = filters.get("PRICE_FILTER")
            if rule is None or price is None:
                raise ExchangeError(f"Binance {request.symbol} is missing a usable PRICE_FILTER.")
            minimum = self._filter_decimal(rule.get("minPrice", "0"), label="PRICE_FILTER.minPrice")
            maximum = self._filter_decimal(rule.get("maxPrice", "0"), label="PRICE_FILTER.maxPrice")
            tick = self._filter_decimal(rule.get("tickSize", "0"), label="PRICE_FILTER.tickSize")
            if minimum > 0 and price < minimum:
                raise ExchangeError(f"Price is below Binance minimum ({minimum}).")
            if maximum > 0 and price > maximum:
                raise ExchangeError(f"Price exceeds Binance maximum ({maximum}).")
            self._require_step_multiple(price, tick, label="Price")

        notional_filters = [
            (name, filters[name])
            for name in ("MIN_NOTIONAL", "NOTIONAL")
            if name in filters
        ]
        needs_market_price = any(
            (
                bool(rule.get("applyToMarket", False))
                if name == "MIN_NOTIONAL"
                else bool(rule.get("applyMinToMarket", False)) or bool(rule.get("applyMaxToMarket", False))
            )
            for name, rule in notional_filters
        ) and request.order_type is OrderType.MARKET and quantity > 0 and quote_quantity is None
        market_reference_price = None
        if needs_market_price:
            try:
                average = client.get_avg_price(symbol=request.symbol)
                market_reference_price = self._filter_decimal(
                    average.get("price") if isinstance(average, dict) else None,
                    label="average market price",
                )
            except Exception as exc:
                if isinstance(exc, ExchangeError):
                    raise
                raise ExchangeError(
                    f"Unable to verify Binance market notional for {request.symbol}; order rejected."
                ) from exc
            if market_reference_price <= 0:
                raise ExchangeError("Binance average market price must be positive.")

        if quote_quantity is not None:
            notional = quote_quantity
        elif price is not None:
            notional = quantity * price
        elif market_reference_price is not None:
            notional = quantity * market_reference_price
        else:
            notional = None

        for name, rule in notional_filters:
            if request.order_type is OrderType.MARKET:
                applies_min = (
                    bool(rule.get("applyToMarket", False))
                    if name == "MIN_NOTIONAL"
                    else bool(rule.get("applyMinToMarket", False))
                )
                applies_max = (
                    False if name == "MIN_NOTIONAL"
                    else bool(rule.get("applyMaxToMarket", False))
                )
                if not applies_min and not applies_max:
                    continue
            else:
                applies_min = True
                applies_max = name == "NOTIONAL"
            if notional is None:
                raise ExchangeError(
                    f"Cannot verify Binance {name} for {request.symbol}; order rejected."
                )
            if applies_min:
                minimum_raw = rule.get("minNotional")
                if minimum_raw not in (None, ""):
                    minimum = self._filter_decimal(minimum_raw, label=f"{name}.minNotional")
                    if minimum > 0 and notional < minimum:
                        raise ExchangeError(f"Order notional is below Binance {name} minimum ({minimum}).")
            if applies_max:
                maximum_raw = rule.get("maxNotional")
                if maximum_raw not in (None, ""):
                    maximum = self._filter_decimal(maximum_raw, label=f"{name}.maxNotional")
                    if maximum > 0 and notional > maximum:
                        raise ExchangeError(f"Order notional exceeds Binance {name} maximum ({maximum}).")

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
        # Resolve unsupported order types before any exchange metadata request.
        normalized_order_type = self._convert_order_type(request.order_type)
        try:
            quantity_decimal = Decimal(str(request.quantity))
            quote_decimal = (
                Decimal(str(quote_quantity)) if quote_quantity is not None else None
            )
            price_decimal = (
                Decimal(str(request.price)) if request.price is not None else None
            )
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ExchangeError("Binance order values must be valid decimals") from exc
        if (
            not quantity_decimal.is_finite()
            or (quote_decimal is not None and not quote_decimal.is_finite())
            or (price_decimal is not None and not price_decimal.is_finite())
        ):
            raise ExchangeError("Binance order values must be finite decimals")

        self._validate_binance_symbol_filters(
            client,
            request,
            quantity=quantity_decimal,
            quote_quantity=quote_decimal,
            price=price_decimal,
        )

        params: dict[str, Any] = {
            "symbol": request.symbol,
            "side": self._convert_side(request.side),
            "type": normalized_order_type,
        }
        if quantity > 0:
            params["quantity"] = format(quantity_decimal, "f")
        else:
            params["quoteOrderQty"] = format(quote_decimal, "f")

        if request.order_type == OrderType.LIMIT:

            params["price"] = format(price_decimal, "f")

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
