"""Dependency-light Paper position history record model.

Kept outside the trade_manager package initializer so read-only maintenance
utilities can validate archived records without importing exchange adapters.
"""
from dataclasses import dataclass, field
import math
import time
from typing import Any, Optional

def _validate_finite_history_payload(value: Any, path: str = "$") -> None:
    """Reject non-JSON values and NaN/Infinity anywhere in archived metadata."""
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} must be finite")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} contains a non-string object key")
            _validate_finite_history_payload(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _validate_finite_history_payload(item, f"{path}[{index}]")
        return
    raise ValueError(f"{path} contains a non-JSON value")


@dataclass(slots=True)
class PositionHistoryRecord:
    position_id: str
    symbol: str
    side: str
    quantity: float
    entry_price: float
    exit_price: float
    stop_loss: float
    take_profit: Optional[float]
    highest_price: float
    lowest_price: float
    max_profit_percent: float
    max_drawdown_percent: float
    opened_at: float
    closed_at: Optional[float]
    close_reason: str
    gross_pnl: float
    realized_pnl: float
    total_fees: float
    entry_fee: float
    exit_fee: float
    holding_hours: float
    roi_percent: float
    entry_metadata: dict = field(default_factory=dict)
    entry_context: dict = field(default_factory=dict)
    exit_metadata: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)
    archived_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        numeric_fields = (
            "quantity",
            "entry_price",
            "exit_price",
            "stop_loss",
            "highest_price",
            "lowest_price",
            "max_profit_percent",
            "max_drawdown_percent",
            "opened_at",
            "gross_pnl",
            "realized_pnl",
            "total_fees",
            "entry_fee",
            "exit_fee",
            "holding_hours",
            "roi_percent",
            "archived_at",
        )
        for field_name in numeric_fields:
            try:
                value = float(getattr(self, field_name))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{field_name} must be finite") from exc
            if not math.isfinite(value):
                raise ValueError(f"{field_name} must be finite")
            setattr(self, field_name, value)

        if self.closed_at is not None:
            try:
                closed_at = float(self.closed_at)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("closed_at must be finite") from exc
            if not math.isfinite(closed_at):
                raise ValueError("closed_at must be finite")
            self.closed_at = closed_at

        if self.take_profit is not None:
            try:
                take_profit = float(self.take_profit)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("take_profit must be finite and positive") from exc
            if not math.isfinite(take_profit) or take_profit <= 0:
                raise ValueError("take_profit must be finite and positive")
            self.take_profit = take_profit

        if (
            not str(self.position_id or "").strip()
            or not str(self.symbol or "").strip()
            or self.quantity <= 0
            or self.entry_price <= 0
            or self.exit_price <= 0
            or self.highest_price <= 0
            or self.lowest_price <= 0
            or self.opened_at <= 0
            or self.archived_at <= 0
            or (self.closed_at is not None and self.closed_at <= 0)
            or self.holding_hours < 0
            or min(self.total_fees, self.entry_fee, self.exit_fee) < 0
        ):
            raise ValueError("position history contains invalid prices, quantities, timestamps or fees")

        for field_name in ("entry_metadata", "entry_context", "exit_metadata", "metadata"):
            value = getattr(self, field_name)
            if not isinstance(value, dict):
                raise ValueError(f"{field_name} must be an object")
            _validate_finite_history_payload(value, f"$.{field_name}")
