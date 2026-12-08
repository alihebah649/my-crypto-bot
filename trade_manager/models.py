"""8.1 - Core position models and enums."""
from dataclasses import dataclass, field
from enum import Enum, auto
import math
import time
from typing import Any, Dict, Optional


class PositionStatus(Enum):
    CREATED = auto()
    OPEN = auto()
    PARTIALLY_CLOSED = auto()
    HOLD = auto()
    REVIEW_REQUIRED = auto()
    CLOSED = auto()
    CANCELLED = auto()
    FAILED = auto()


class PositionSide(Enum):
    LONG = auto()  # Spot only


class PositionCloseReason(Enum):
    NONE = auto()
    TAKE_PROFIT = auto()
    STOP_LOSS = auto()
    TRAILING_STOP = auto()
    BREAK_EVEN = auto()
    MANUAL = auto()
    REVIEW_EXIT = auto()
    RECOVERY_FAILED = auto()
    EMERGENCY_EXIT = auto()


@dataclass(slots=True)
class Position:
    position_id: str
    symbol: str
    side: PositionSide
    status: PositionStatus
    quantity: float
    entry_price: float
    current_price: float
    stop_loss: float
    take_profit: Optional[float]
    highest_price: float = 0.0
    lowest_price: float = 0.0
    entered_hold_at: Optional[float] = None
    review_required_at: Optional[float] = None
    max_profit_percent: float = 0.0
    max_drawdown_percent: float = 0.0
    hold_reason: str = ""
    entry_metadata: Dict[str, Any] = field(default_factory=dict)
    exit_metadata: Dict[str, Any] = field(default_factory=dict)
    entry_context: Dict[str, Any] = field(default_factory=dict)
    hold_context: Dict[str, Any] = field(default_factory=dict)
    opened_at: float = field(default_factory=time.time)
    closed_at: Optional[float] = None
    close_reason: PositionCloseReason = PositionCloseReason.NONE
    exchange_order_id: Optional[str] = None
    client_order_id: Optional[str] = None
    gross_pnl: float = 0.0
    realized_pnl: float = 0.0
    total_fees: float = 0.0
    entry_fee: float = 0.0
    exit_fee: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        required_values = {
            "quantity": self.quantity,
            "entry_price": self.entry_price,
            "current_price": self.current_price,
            "stop_loss": self.stop_loss,
            "gross_pnl": self.gross_pnl,
            "realized_pnl": self.realized_pnl,
            "total_fees": self.total_fees,
            "entry_fee": self.entry_fee,
            "exit_fee": self.exit_fee,
            "max_profit_percent": self.max_profit_percent,
            "max_drawdown_percent": self.max_drawdown_percent,
        }
        for name, raw_value in required_values.items():
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{name} must be finite") from exc
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            setattr(self, name, value)

        # Legacy core-position conversion uses 0.0 to mean that a live
        # current-price or stop level has not yet been populated. Keep that
        # sentinel compatible while ensuring it can never be NaN/Infinity.
        if self.quantity <= 0 or self.entry_price <= 0:
            raise ValueError("quantity and entry_price must be positive")
        if self.current_price < 0 or self.stop_loss < 0:
            raise ValueError("current_price and stop_loss must be non-negative")
        if self.take_profit is not None:
            try:
                take_profit = float(self.take_profit)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("take_profit must be finite and positive") from exc
            if not math.isfinite(take_profit) or take_profit <= 0:
                raise ValueError("take_profit must be finite and positive")
            self.take_profit = take_profit
        if self.total_fees < 0 or self.entry_fee < 0 or self.exit_fee < 0:
            raise ValueError("fees must be non-negative")
        for name in ("highest_price", "lowest_price"):
            try:
                value = float(getattr(self, name))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{name} must be finite") from exc
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            setattr(self, name, self.entry_price if value <= 0 else value)

    def update_highest_price(self, price: float) -> bool:
        price = self._validated_price(price)
        if price > self.highest_price:
            self.highest_price = price
            return True
        return False

    def update_lowest_price(self, price: float) -> bool:
        price = self._validated_price(price)
        if price < self.lowest_price:
            self.lowest_price = price
            return True
        return False

    def update_max_profit(self, price: float) -> bool:
        price = self._validated_price(price)
        pct = ((price - self.entry_price) / self.entry_price) * 100.0
        if pct > self.max_profit_percent:
            self.max_profit_percent = pct
            return True
        return False

    def update_max_drawdown(self, price: float) -> bool:
        price = self._validated_price(price)
        pct = ((self.entry_price - price) / self.entry_price) * 100.0
        if pct > self.max_drawdown_percent:
            self.max_drawdown_percent = pct
            return True
        return False

    @staticmethod
    def _validated_price(price: float) -> float:
        try:
            value = float(price)
        except (TypeError, ValueError) as exc:
            raise ValueError("market price must be finite and positive") from exc
        if not math.isfinite(value) or value <= 0:
            raise ValueError("market price must be finite and positive")
        return value
