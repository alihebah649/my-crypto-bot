"""Binance Spot-side protection primitives.

This module is deliberately isolated from strategy and Trade Manager.  It does
not decide *when* a position should exit; it only places/cancels the exchange-
side protective SELL OCO and reads back open orders so a higher-level runtime
can reconcile state after restart or market-data outages.

The caller must inject an already authenticated Binance client.  Paper trading
must never instantiate this class with the live trading client.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Protocol


class BinanceProtectionClient(Protocol):
    def create_oco_order(self, **kwargs: Any) -> dict[str, Any]: ...
    def get_open_orders(self, *, symbol: str) -> list[dict[str, Any]]: ...
    def cancel_order(self, *, symbol: str, orderId: Any) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class ProtectionRequest:
    symbol: str
    quantity: float
    take_profit_price: float
    stop_price: float
    stop_limit_price: float

    def validate(self) -> None:
        if not self.symbol:
            raise ValueError("symbol is required")
        for name, raw_value in (
            ("quantity", self.quantity),
            ("take_profit_price", self.take_profit_price),
            ("stop_price", self.stop_price),
            ("stop_limit_price", self.stop_limit_price),
        ):
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{name} must be finite and positive") from exc
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
            object.__setattr__(self, name, value)
        if self.take_profit_price <= 0 or self.stop_price <= 0 or self.stop_limit_price <= 0:
            raise ValueError("protection prices must be positive")
        if not self.stop_limit_price < self.stop_price:
            raise ValueError("stop_limit_price must be below stop_price for a SELL protection order")
        if not self.take_profit_price > self.stop_price:
            raise ValueError("take_profit_price must be above stop_price for a SELL protection order")


class BinanceSpotProtection:
    """Small, deterministic wrapper around Binance Spot OCO protection."""

    def __init__(
        self,
        client: BinanceProtectionClient,
        *,
        live_orders_enabled: bool = False,
    ) -> None:
        self._client = client
        self.live_orders_enabled = bool(live_orders_enabled)

    def place_sell_protection(self, request: ProtectionRequest) -> dict[str, Any]:
        if not self.live_orders_enabled:
            raise RuntimeError("Binance protection order submission is disabled by default")
        request.validate()
        # Keep the exact exchange operation here and nowhere in strategy code.
        return self._client.create_oco_order(
            symbol=request.symbol.upper(),
            side="SELL",
            quantity=request.quantity,
            price=str(request.take_profit_price),
            stopPrice=str(request.stop_price),
            stopLimitPrice=str(request.stop_limit_price),
            stopLimitTimeInForce="GTC",
        )

    def open_protection_orders(self, symbol: str) -> list[dict[str, Any]]:
        return list(self._client.get_open_orders(symbol=symbol.upper()))

    def cancel_order(self, symbol: str, order_id: Any) -> dict[str, Any]:
        if not self.live_orders_enabled:
            raise RuntimeError("Binance protection order cancellation is disabled by default")
        return self._client.cancel_order(symbol=symbol.upper(), orderId=order_id)

    @staticmethod
    def has_active_sell_protection(
        orders: list[dict[str, Any]],
        *,
        quantity: float | None = None,
        stop_price: float | None = None,
    ) -> bool:
        """Return True only when an active SELL stop-loss protection exists.

        A take-profit-only order is not sufficient protection for a live Spot
        position because it provides no downside guard.  Reconciliation must
        therefore require the stop leg specifically; the exchange response is
        the source of truth for this check.
        """
        active = {"NEW", "PARTIALLY_FILLED", "PENDING_NEW"}
        try:
            normalized_quantity = None if quantity is None else float(quantity)
            normalized_stop_price = None if stop_price is None else float(stop_price)
        except (TypeError, ValueError, OverflowError):
            return False
        if normalized_quantity is not None and (
            not math.isfinite(normalized_quantity) or normalized_quantity <= 0
        ):
            return False
        if normalized_stop_price is not None and (
            not math.isfinite(normalized_stop_price) or normalized_stop_price <= 0
        ):
            return False
        for order in orders:
            if not isinstance(order, dict):
                continue
            if str(order.get("side", "")).upper() != "SELL":
                continue
            if str(order.get("status", "")).upper() not in active:
                continue
            order_type = str(order.get("type", "")).upper()
            if order_type not in {"STOP_LOSS_LIMIT", "STOP_LOSS"}:
                continue
            if quantity is not None:
                try:
                    candidate = float(order.get("origQty", 0.0) or 0.0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(candidate) or candidate <= 0 or abs(candidate - normalized_quantity) > max(abs(normalized_quantity) * 1e-8, 1e-12):
                    continue
            if stop_price is not None:
                try:
                    candidate = float(order.get("stopPrice", 0.0) or 0.0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(candidate) or candidate <= 0 or abs(candidate - normalized_stop_price) > max(abs(normalized_stop_price) * 1e-8, 1e-12):
                    continue
            return True
        return False
