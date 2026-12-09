from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from typing import Optional

from core.execution_models import (
    ExecutionRequest,
    OrderSide,
    OrderType,
)

from core.execution_exceptions import (
    ValidationError,
    InvalidPriceError,
    InvalidQuantityError,
    InvalidSymbolError,
)


# ==========================================================
# Validation Report
# ==========================================================

@dataclass(slots=True)
class ValidationReport:
    """
    نتيجة عملية التحقق.

    لا ترمي الاستثناءات مباشرة، بل تجمع جميع الأخطاء
    ليقرر Execution Engine كيف يتعامل معها.
    """

    valid: bool = True

    errors: list[str] = field(default_factory=list)

    warnings: list[str] = field(default_factory=list)

    def add_error(self, message: str) -> None:
        self.valid = False
        self.errors.append(message)

    def add_warning(self, message: str) -> None:
        self.warnings.append(message)

    @property
    def has_errors(self) -> bool:
        return len(self.errors) > 0

    @property
    def has_warnings(self) -> bool:
        return len(self.warnings) > 0


# ==========================================================
# Execution Validator
# ==========================================================

class ExecutionValidator:
    """
    مسؤول عن التحقق من صحة طلب التنفيذ
    قبل دخوله إلى Execution Engine.
    """

    def __init__(
        self,
        *,
        max_quantity: float = 1_000_000,
        max_price: float = 10_000_000,
        min_price: float = 0.0,
        max_slippage: float = 0.05,
        allow_empty_client_id: bool = True,
    ):

        limits = {
            "max_quantity": max_quantity,
            "max_price": max_price,
            "min_price": min_price,
            "max_slippage": max_slippage,
        }
        for name, raw_value in limits.items():
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{name} must be finite") from exc
            if not isfinite(value):
                raise ValueError(f"{name} must be finite")
            if name in {"max_quantity", "max_price"} and value <= 0:
                raise ValueError(f"{name} must be positive")
            if name in {"min_price", "max_slippage"} and value < 0:
                raise ValueError(f"{name} must be non-negative")
            setattr(self, name, value)

        self.allow_empty_client_id = allow_empty_client_id

    # ======================================================
    # Public API
    # ======================================================

    def validate(
        self,
        request: ExecutionRequest,
    ) -> ValidationReport:

        report = ValidationReport()

        self._validate_symbol(request, report)

        self._validate_side(request, report)

        self._validate_order_type(request, report)

        self._validate_quantity(request, report)

        self._validate_price(request, report)

        self._validate_stop_price(request, report)

        self._validate_slippage(request, report)

        self._validate_timeout(request, report)

        self._validate_client_order_id(request, report)

        return report

    def validate_or_raise(
        self,
        request: ExecutionRequest,
    ) -> None:

        report = self.validate(request)

        if report.valid:
            return

        raise ValidationError(
            "; ".join(report.errors),
            request.request_id,
        )

    # ======================================================
    # Symbol
    # ======================================================

    def _validate_symbol(
        self,
        request: ExecutionRequest,
        report: ValidationReport,
    ) -> None:

        symbol = str(request.symbol or "").strip()

        if not symbol:
            report.add_error("Symbol is empty.")
            return

        if len(symbol) < 4:
            report.add_error(
                "Symbol length is invalid."
            )
            return

        if " " in symbol:
            report.add_error(
                "Symbol contains spaces."
            )

        if symbol != symbol.upper():
            report.add_warning(
                "Symbol should be uppercase."
            )

    # ======================================================
    # Side
    # ======================================================

    def _validate_side(self, request: ExecutionRequest, report: ValidationReport) -> None:
        if request.side not in (OrderSide.BUY, OrderSide.SELL):
            report.add_error("Order side must be BUY or SELL.")

    # ======================================================
    # Order Type
    # ======================================================

    def _validate_order_type(self, request: ExecutionRequest, report: ValidationReport) -> None:
        if request.order_type not in tuple(OrderType):
            report.add_error("Order type must be MARKET, LIMIT, STOP_MARKET or STOP_LIMIT.")

    # ======================================================
    # Quantity
    # ======================================================

    def _validate_quantity(
        self,
        request: ExecutionRequest,
        report: ValidationReport,
    ) -> None:

        try:
            qty = float(request.quantity)
        except (TypeError, ValueError):
            report.add_error("Quantity must be a finite number.")
            return
        if not isfinite(qty):
            report.add_error("Quantity must be a finite number.")
            return

        if qty < 0:
            report.add_error("Quantity must not be negative.")
            return

        if qty == 0:
            if (
                request.order_type == OrderType.MARKET
                and request.side == OrderSide.BUY
                and request.quote_quantity is not None
            ):
                try:
                    quote_quantity = float(request.quote_quantity)
                except (TypeError, ValueError, OverflowError):
                    report.add_error("Quote quantity must be a finite positive number.")
                    return
                if not isfinite(quote_quantity) or quote_quantity <= 0:
                    report.add_error("Quote quantity must be a finite positive number.")
                    return
                return
            report.add_error(
                "Quantity must be positive, except for a market BUY with valid quote_quantity."
            )
            return

        if request.quote_quantity is not None:
            report.add_error("Specify either base quantity or quote quantity, not both.")
            return

        if qty > self.max_quantity:
            report.add_error(
                f"Quantity exceeds maximum ({self.max_quantity})."
            )

    # ======================================================
    # Price
    # ======================================================

    def _validate_price(
        self,
        request: ExecutionRequest,
        report: ValidationReport,
    ) -> None:

        if request.price is None:
            if request.order_type == OrderType.MARKET:
                return
            report.add_error("Price is required.")
            return

        try:
            price = float(request.price)
        except (TypeError, ValueError):
            report.add_error("Price must be a finite number.")
            return
        if not isfinite(price):
            report.add_error("Price must be a finite number.")
            return

        if request.order_type == OrderType.MARKET:
            if price <= 0:
                report.add_error("Market price, when supplied, must be positive.")
            return

        if price <= self.min_price:
            report.add_error(
                "Price must be positive."
            )

        if price > self.max_price:
            report.add_error(
                f"Price exceeds maximum ({self.max_price})."
            )

    # ======================================================
    # Stop Price
    # ======================================================

    def _validate_stop_price(
        self,
        request: ExecutionRequest,
        report: ValidationReport,
    ) -> None:

        if request.stop_price is None:
            return

        try:
            stop_price = float(request.stop_price)
        except (TypeError, ValueError):
            report.add_error("Stop price must be a finite number.")
            return
        if not isfinite(stop_price):
            report.add_error("Stop price must be a finite number.")
            return

        if stop_price <= 0:
            report.add_error(
                "Stop price must be greater than zero."
            )

        if stop_price > self.max_price:
            report.add_error(
                "Stop price exceeds maximum."
            )

    # ======================================================
    # Slippage
    # ======================================================

    def _validate_slippage(
        self,
        request: ExecutionRequest,
        report: ValidationReport,
    ) -> None:

        try:
            max_slippage = float(request.max_slippage)
        except (TypeError, ValueError):
            report.add_error("Maximum slippage must be a finite number.")
            return
        if not isfinite(max_slippage):
            report.add_error("Maximum slippage must be a finite number.")
            return

        if max_slippage < 0:
            report.add_error(
                "Negative slippage is invalid."
            )

        if max_slippage > self.max_slippage:
            report.add_warning(
                "Maximum slippage is unusually high."
            )

    # ======================================================
    # Timeout
    # ======================================================

    def _validate_timeout(
        self,
        request: ExecutionRequest,
        report: ValidationReport,
    ) -> None:

        try:
            timeout_seconds = float(request.timeout_seconds)
        except (TypeError, ValueError):
            report.add_error("Timeout must be a finite number.")
            return
        if not isfinite(timeout_seconds):
            report.add_error("Timeout must be a finite number.")
            return

        if timeout_seconds <= 0:
            report.add_error(
                "Timeout must be greater than zero."
            )

        elif timeout_seconds > 300:
            report.add_warning(
                "Very large timeout."
            )

    # ======================================================
    # Client Order ID
    # ======================================================

    def _validate_client_order_id(
        self,
        request: ExecutionRequest,
        report: ValidationReport,
    ) -> None:

        if self.allow_empty_client_id:
            return

        if not str(request.client_order_id or "").strip():
            report.add_error(
                "Client order id is required."
            )

    # ======================================================
    # Order Rules
    # ======================================================

    def validate_order_rules(
        self,
        request: ExecutionRequest,
    ) -> None:
        # Keep this legacy public API as strict as validate()/validate_or_raise;
        # it must never mark a malformed request as validated.
        report = self.validate(request)
        if report.valid:
            request.mark_validated()
            return

        errors = "; ".join(report.errors)
        if any("quantity" in error.lower() for error in report.errors):
            raise InvalidQuantityError(request.quantity, request.request_id)
        if any("price" in error.lower() for error in report.errors):
            raw_price = request.price if request.price is not None else 0.0
            raise InvalidPriceError(raw_price, request.request_id)
        if any("symbol" in error.lower() for error in report.errors):
            raise InvalidSymbolError(request.symbol, request.request_id)
        raise ValidationError(errors, request.request_id)

    # ======================================================
    # Convenience
    # ======================================================

    def __call__(
        self,
        request: ExecutionRequest,
    ) -> ValidationReport:

        return self.validate(request)
