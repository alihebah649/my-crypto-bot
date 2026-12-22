"""Shared trade-intent replication primitives for multi-account execution.

The trading engine produces one market decision. This module converts that
decision into account-specific execution plans without fetching market data,
re-evaluating indicators, or executing exchange orders.

Per-account balance/position state remains an execution-time concern.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Any
from uuid import uuid4

from core.execution_models import OrderSide


class ReplicationAction(str, Enum):
    OPEN = "OPEN"
    CLOSE = "CLOSE"


@dataclass(frozen=True, slots=True)
class MasterTradeIntent:
    """Canonical trade instruction emitted once by the trading engine."""

    intent_id: str
    symbol: str
    side: OrderSide
    action: ReplicationAction
    reference_capital: float
    target_position_value: float = 0.0
    reference_entry_price: float | None = None
    reference_close_price: float | None = None
    close_fraction: float = 1.0
    trade_mode: str = ""
    stop_loss_price: float | None = None
    strategy_snapshot_id: str = ""
    master_position_id: str | None = None
    metadata: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not str(self.intent_id).strip():
            raise ValueError("intent_id must not be empty")
        if not str(self.symbol).strip():
            raise ValueError("symbol must not be empty")
        if not isinstance(self.side, OrderSide):
            raise ValueError("side must be a supported OrderSide")
        if not isinstance(self.action, ReplicationAction):
            raise ValueError("action must be a supported ReplicationAction")
        if self.action is ReplicationAction.CLOSE and self.side is not OrderSide.SELL:
            raise ValueError("CLOSE intent must use SELL side")

        numeric_fields = {
            "reference_capital": self.reference_capital,
            "target_position_value": self.target_position_value,
            "close_fraction": self.close_fraction,
        }
        if self.reference_entry_price is not None:
            numeric_fields["reference_entry_price"] = self.reference_entry_price
        if self.reference_close_price is not None:
            numeric_fields["reference_close_price"] = self.reference_close_price
        if self.stop_loss_price is not None:
            numeric_fields["stop_loss_price"] = self.stop_loss_price

        normalized = {}
        for name, raw_value in numeric_fields.items():
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{name} must be finite") from exc
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            normalized[name] = value

        if normalized["reference_capital"] <= 0.0:
            raise ValueError("reference_capital must be positive")
        if self.action is ReplicationAction.OPEN:
            if normalized["target_position_value"] <= 0.0:
                raise ValueError("OPEN intent requires a positive target_position_value")
            if self.reference_entry_price is None or normalized["reference_entry_price"] <= 0.0:
                raise ValueError("OPEN intent requires a positive reference_entry_price")
        if self.action is ReplicationAction.CLOSE and not 0.0 < normalized["close_fraction"] <= 1.0:
            raise ValueError("CLOSE intent close_fraction must be finite and in (0, 1]")
        for name in ("reference_close_price", "stop_loss_price"):
            if name in normalized and normalized[name] <= 0.0:
                raise ValueError(f"{name} must be positive")

        for name, value in normalized.items():
            object.__setattr__(self, name, value)
        object.__setattr__(self, "symbol", str(self.symbol).strip().upper())

    @property
    def target_allocation_percent(self) -> float:
        """Fraction of reference capital allocated by the master order."""
        return self.target_position_value / self.reference_capital

    @classmethod
    def open(
        cls,
        *,
        symbol: str,
        side: OrderSide,
        reference_capital: float,
        target_position_value: float,
        reference_entry_price: float,
        trade_mode: str = "",
        stop_loss_price: float | None = None,
        strategy_snapshot_id: str = "",
        master_position_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        intent_id: str | None = None,
    ) -> "MasterTradeIntent":
        return cls(
            intent_id=intent_id or f"INTENT-{uuid4().hex[:16]}",
            symbol=symbol.upper(),
            side=side,
            action=ReplicationAction.OPEN,
            reference_capital=reference_capital,
            target_position_value=target_position_value,
            reference_entry_price=reference_entry_price,
            trade_mode=str(trade_mode or "").upper(),
            stop_loss_price=stop_loss_price,
            strategy_snapshot_id=str(strategy_snapshot_id or ""),
            master_position_id=str(master_position_id) if master_position_id else None,
            metadata=dict(metadata or {}),
        )

    @classmethod
    def close(
        cls,
        *,
        symbol: str,
        side: OrderSide = OrderSide.SELL,
        reference_capital: float = 1.0,
        close_fraction: float = 1.0,
        trade_mode: str = "",
        strategy_snapshot_id: str = "",
        master_position_id: str | None = None,
        reference_close_price: float | None = None,
        metadata: dict[str, Any] | None = None,
        intent_id: str | None = None,
    ) -> "MasterTradeIntent":
        return cls(
            intent_id=intent_id or f"INTENT-{uuid4().hex[:16]}",
            symbol=symbol.upper(),
            side=side,
            action=ReplicationAction.CLOSE,
            reference_capital=reference_capital,
            reference_close_price=reference_close_price,
            close_fraction=close_fraction,
            trade_mode=str(trade_mode or "").upper(),
            strategy_snapshot_id=str(strategy_snapshot_id or ""),
            master_position_id=str(master_position_id) if master_position_id else None,
            metadata=dict(metadata or {}),
        )


@dataclass(frozen=True, slots=True)
class FollowerAccount:
    """Minimal follower state needed before an execution plan is built."""

    connection_id: str
    capital_basis: float
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.connection_id, str) or not self.connection_id.strip():
            raise ValueError("connection_id must be a non-empty string")
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a boolean")
        if isinstance(self.capital_basis, bool):
            raise ValueError("capital_basis must be finite and positive")
        try:
            capital_basis = float(self.capital_basis)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("capital_basis must be finite and positive") from exc
        if not math.isfinite(capital_basis) or capital_basis <= 0.0:
            raise ValueError("capital_basis must be finite and positive")
        object.__setattr__(self, "capital_basis", capital_basis)


@dataclass(frozen=True, slots=True)
class ReplicaInstruction:
    """Account-specific plan derived from one shared MasterTradeIntent."""

    intent_id: str
    connection_id: str
    symbol: str
    side: OrderSide
    action: ReplicationAction
    target_quote_value: float = 0.0
    reference_entry_price: float | None = None
    reference_close_price: float | None = None
    stop_loss_price: float | None = None
    close_fraction: float = 0.0
    trade_mode: str = ""
    strategy_snapshot_id: str = ""
    master_position_id: str | None = None
    metadata: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not str(self.intent_id).strip() or not str(self.connection_id).strip() or not str(self.symbol).strip():
            raise ValueError("replica instruction identity fields must not be empty")
        if not isinstance(self.side, OrderSide) or not isinstance(self.action, ReplicationAction):
            raise ValueError("replica instruction side and action must be supported enums")
        if self.action is ReplicationAction.CLOSE and self.side is not OrderSide.SELL:
            raise ValueError("CLOSE replica instruction must use SELL side")
        numeric_fields = {
            "target_quote_value": self.target_quote_value,
            "close_fraction": self.close_fraction,
        }
        for name in ("reference_entry_price", "reference_close_price", "stop_loss_price"):
            value = getattr(self, name)
            if value is not None:
                numeric_fields[name] = value
        normalized = {}
        for name, raw_value in numeric_fields.items():
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{name} must be finite") from exc
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            normalized[name] = value
        if self.action is ReplicationAction.OPEN:
            if normalized["target_quote_value"] <= 0.0:
                raise ValueError("OPEN replica target must be finite and positive")
            if "reference_entry_price" not in normalized or normalized["reference_entry_price"] <= 0.0:
                raise ValueError("OPEN replica reference price must be finite and positive")
        elif not 0.0 < normalized["close_fraction"] <= 1.0:
            raise ValueError("CLOSE replica fraction must be finite and in (0, 1]")
        for name in ("reference_entry_price", "reference_close_price", "stop_loss_price"):
            if name in normalized and normalized[name] <= 0.0:
                raise ValueError(f"{name} must be positive")
        for name, value in normalized.items():
            object.__setattr__(self, name, value)
        object.__setattr__(self, "symbol", str(self.symbol).strip().upper())


class TradeReplicationPlanner:
    """Pure fan-out planner; it does not access market data or execute orders."""

    MARKET_DATA_SCOPE = "SHARED"

    @classmethod
    def plan(
        cls,
        intent: MasterTradeIntent,
        followers: list[FollowerAccount] | tuple[FollowerAccount, ...],
    ) -> list[ReplicaInstruction]:
        instructions: list[ReplicaInstruction] = []

        for follower in followers:
            if not follower.enabled:
                continue

            metadata = {
                "market_data_scope": cls.MARKET_DATA_SCOPE,
                "source_intent_id": intent.intent_id,
                **dict(intent.metadata or {}),
            }

            if intent.action is ReplicationAction.OPEN:
                target_quote_value = follower.capital_basis * intent.target_allocation_percent
                instructions.append(
                    ReplicaInstruction(
                        intent_id=intent.intent_id,
                        connection_id=follower.connection_id,
                        symbol=intent.symbol,
                        side=intent.side,
                        action=ReplicationAction.OPEN,
                        target_quote_value=target_quote_value,
                        reference_entry_price=intent.reference_entry_price,
                        stop_loss_price=intent.stop_loss_price,
                        trade_mode=intent.trade_mode,
                        strategy_snapshot_id=intent.strategy_snapshot_id,
                        master_position_id=intent.master_position_id or intent.intent_id,
                        reference_close_price=intent.reference_close_price,
                        metadata=metadata,
                    )
                )
            else:
                instructions.append(
                    ReplicaInstruction(
                        intent_id=intent.intent_id,
                        connection_id=follower.connection_id,
                        symbol=intent.symbol,
                        side=intent.side,
                        action=ReplicationAction.CLOSE,
                        reference_close_price=intent.reference_close_price,
                        close_fraction=intent.close_fraction,
                        trade_mode=intent.trade_mode,
                        strategy_snapshot_id=intent.strategy_snapshot_id,
                        master_position_id=intent.master_position_id or intent.intent_id,
                        metadata=metadata,
                    )
                )

        return instructions


__all__ = [
    "FollowerAccount",
    "MasterTradeIntent",
    "ReplicaInstruction",
    "ReplicationAction",
    "TradeReplicationPlanner",
]
