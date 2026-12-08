"""Application-level composition for the modular Trade Manager."""
from __future__ import annotations
from dataclasses import dataclass, field
import math
from typing import Any, Mapping, Optional, Protocol
from trade_manager.facade import PositionManagementFacade
from trade_manager.integration_contracts import RiskSizingApproval, RiskSizingRequest
from trade_manager.models import Position

@dataclass(frozen=True, slots=True)
class EntrySignal:
    symbol: str
    entry_price: float
    stop_loss: float
    take_profit: Optional[float] = None
    signal_strength: float = 0.0
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not str(self.symbol or "").strip():
            raise ValueError("entry signal symbol must not be empty")
        numeric_fields = {
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "signal_strength": self.signal_strength,
        }
        if self.take_profit is not None:
            numeric_fields["take_profit"] = self.take_profit
        normalized = {}
        for name, raw_value in numeric_fields.items():
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{name} must be finite") from exc
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            normalized[name] = value
        if normalized["entry_price"] <= 0 or normalized["stop_loss"] <= 0:
            raise ValueError("entry and stop prices must be positive")
        if normalized["stop_loss"] >= normalized["entry_price"]:
            raise ValueError("stop loss must be below the long entry price")
        if self.take_profit is not None and normalized["take_profit"] <= 0:
            raise ValueError("take profit must be positive")
        if not isinstance(self.metadata, Mapping):
            raise ValueError("entry signal metadata must be a mapping")
        for name, value in normalized.items():
            object.__setattr__(self, name, value)
        object.__setattr__(self, "symbol", str(self.symbol).strip().upper())
        object.__setattr__(self, "metadata", dict(self.metadata))


class EntryRiskGateway(Protocol):
    def approve(self, request: RiskSizingRequest) -> RiskSizingApproval: ...

class EntryRiskProvider(Protocol):
    def account_equity(self) -> float: ...
    def free_balance(self) -> float: ...
    def estimated_fee(self, *, symbol: str, quantity: float, price: float) -> float: ...

class TradeManagerApplicationCoordinator:
    """Single application entry point: signal -> risk -> facade -> execution."""
    def __init__(self, *, facade: PositionManagementFacade, risk_gateway: EntryRiskGateway,
                 account_provider: EntryRiskProvider) -> None:
        self.facade = facade
        self.risk_gateway = risk_gateway
        self.account_provider = account_provider

    def open_from_signal(self, signal: EntrySignal) -> Optional[Position]:
        if not isinstance(signal, EntrySignal):
            return None
        try:
            equity = float(self.account_provider.account_equity())
            free_balance = float(self.account_provider.free_balance())
        except (TypeError, ValueError, OverflowError, Exception):
            return None
        if (
            not math.isfinite(equity) or not math.isfinite(free_balance)
            or equity <= 0 or free_balance <= 0
        ):
            return None

        preliminary = RiskSizingRequest(
            symbol=signal.symbol,
            entry_price=signal.entry_price,
            stop_loss=signal.stop_loss,
            account_equity=equity,
            free_balance=free_balance,
            leverage=1.0,
        )
        try:
            approval = self.risk_gateway.approve(preliminary)
            if approval is None or approval.approved is not True:
                return None
            quantity = float(approval.quantity)
            if not math.isfinite(quantity) or quantity <= 0:
                return None
            estimated_fee = float(self.account_provider.estimated_fee(
                symbol=signal.symbol,
                quantity=quantity,
                price=signal.entry_price,
            ))
        except Exception:
            return None
        if not math.isfinite(estimated_fee) or estimated_fee < 0:
            return None

        entry_metadata = {
            "signal_strength": signal.signal_strength,
            **dict(signal.metadata),
            "composition": "TradeManagerApplicationCoordinator",
            "risk_reason": str(getattr(approval, "reason", "") or ""),
        }
        try:
            return self.facade.open_position(
                symbol=signal.symbol,
                quantity=quantity,
                entry_price=signal.entry_price,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
                entry_metadata=entry_metadata,
                account_equity=equity,
                free_balance=free_balance,
                estimated_fee=estimated_fee,
            )
        except Exception:
            return None


__all__ = ["EntrySignal", "EntryRiskGateway", "EntryRiskProvider", "TradeManagerApplicationCoordinator"]
