"""8.5 - Position lifecycle controller.

State mutation is deliberately downstream of execution. A rejected/failed
execution never marks a Position CLOSED.
"""
from __future__ import annotations
import hashlib
import math
import threading
import time
from typing import List, Optional, Tuple
from .calculator import PositionCalculator
from .integration_contracts import ExecutionGateway
from .models import Position, PositionCloseReason, PositionStatus
from .repository import PositionRepository
from .risk_manager import PositionExitDecision, PositionExitReason, PositionRiskManager


class PositionController:
    def __init__(self, risk_manager: PositionRiskManager, repository: PositionRepository,
                 execution_gateway: Optional[ExecutionGateway] = None,
                 history_service=None):
        self.repository = repository
        self._risk_manager = risk_manager
        self.execution_gateway = execution_gateway
        self.history_service = history_service
        self._lock = threading.RLock()

    def add_position(self, position: Position) -> None:
        with self._lock: self.repository.add(position)
    def update_position(self, position: Position) -> None:
        with self._lock: self.repository.update(position)
    def get_position(self, position_id: str) -> Optional[Position]: return self.repository.get(position_id)
    def get_all_positions(self) -> List[Position]: return self.repository.get_all()

    def update_market_price(self, symbol: str, current_price: float) -> None:
        try:
            current_price = float(current_price)
        except (TypeError, ValueError) as exc:
            raise ValueError("current_price must be a finite positive number") from exc
        if not math.isfinite(current_price) or current_price <= 0:
            raise ValueError("current_price must be a finite positive number")
        with self._lock:
            for position in self.repository.get_by_symbol(symbol):
                if position.status in {PositionStatus.OPEN,PositionStatus.HOLD,PositionStatus.REVIEW_REQUIRED}:
                    position.current_price=current_price;position.update_highest_price(current_price)
                    position.update_lowest_price(current_price);position.update_max_profit(current_price)
                    position.update_max_drawdown(current_price);self.repository.update(position)

    def evaluate_positions(self)->List[Tuple[Position,PositionExitDecision]]:
        decisions=[]
        with self._lock:
            for position in self.repository.get_open_positions():
                if position.status in {PositionStatus.OPEN,PositionStatus.HOLD}:
                    decisions.append((position,self._risk_manager.evaluate(position)))
        return decisions

    def execute_exit_decision(self, position_id: str, decision: PositionExitDecision,
                              calculator: PositionCalculator) -> Optional[Position]:
        with self._lock:
            position=self.repository.get(position_id)
            if not position:return None
            if decision.review_required:
                position.status=PositionStatus.REVIEW_REQUIRED;position.review_required_at=time.time();self.repository.update(position);return position
            if not decision.should_exit:return position
            if position.status not in {PositionStatus.OPEN,PositionStatus.HOLD,PositionStatus.REVIEW_REQUIRED}:return None
            if self.execution_gateway is None:
                return None

            # Protected exits are triggered by the observed market price but
            # must execute at the protected position level in Paper Trading.
            # This also keeps Break-Even protection compatible with the
            # fee-aware floor: the stop itself is the authoritative requested
            # execution level, not the later polling price.
            protected_exit = decision.reason in {
                PositionExitReason.STOP_LOSS,
                PositionExitReason.BREAK_EVEN,
            }
            requested_exit_price = float(position.stop_loss) if protected_exit else float(decision.exit_price)

            if decision.reason is PositionExitReason.BREAK_EVEN:
                break_even_price = calculator.break_even_price(position)
                if requested_exit_price < break_even_price:
                    return position

            # Validate all persisted partial-close accounting before submitting
            # another sell. Rejecting malformed state after a successful sell
            # would leave owned quantity and lifecycle state out of sync.
            try:
                current_quantity = float(position.quantity)
                entry_price = float(position.entry_price)
                entry_fee = float(position.entry_fee)
                exit_fee = float(position.exit_fee)
                gross_pnl = float(position.gross_pnl)
                realized_pnl = float(position.realized_pnl)
                total_fees = float(position.total_fees)
                requested_exit_price = float(requested_exit_price)
            except (TypeError, ValueError, OverflowError):
                return None
            if (
                not all(math.isfinite(value) for value in (
                    current_quantity,
                    entry_price,
                    entry_fee,
                    exit_fee,
                    gross_pnl,
                    realized_pnl,
                    total_fees,
                    requested_exit_price,
                ))
                or current_quantity <= 0
                or entry_price <= 0
                or entry_fee < 0
                or exit_fee < 0
                or total_fees < 0
                or requested_exit_price <= 0
            ):
                return None
            # Position is mutable and may have been restored from legacy or
            # external state. Validate every container used after a successful
            # SELL before submitting it, so malformed metadata cannot leave an
            # exchange fill without a corresponding lifecycle update.
            if not isinstance(position.metadata, dict):
                return None
            if not isinstance(position.exit_metadata, dict):
                return None
            prior_exit_metadata = dict(position.exit_metadata)
            try:
                cumulative_closed_qty = float(
                    prior_exit_metadata.get("cumulative_closed_quantity", 0.0) or 0.0
                )
                original_total_qty = float(
                    prior_exit_metadata.get(
                        "original_quantity", current_quantity + cumulative_closed_qty
                    )
                )
            except (TypeError, ValueError, OverflowError):
                return None
            if (
                not math.isfinite(cumulative_closed_qty) or cumulative_closed_qty < 0
                or not math.isfinite(original_total_qty) or original_total_qty <= 0
                or not math.isclose(
                    current_quantity + cumulative_closed_qty,
                    original_total_qty,
                    rel_tol=1e-9,
                    abs_tol=1e-8,
                )
            ):
                return None
            raw_partial_records = prior_exit_metadata.get("partial_exit_records")
            raw_exit_fill_records = prior_exit_metadata.get("exit_fill_records")
            if (
                raw_partial_records is not None and not isinstance(raw_partial_records, list)
            ) or (
                raw_exit_fill_records is not None and not isinstance(raw_exit_fill_records, list)
            ):
                return None

            # Reuse one close-intent client id after an ambiguous timeout or
            # network failure. It is distinct from the entry id and changes only
            # after a completed tranche, preventing duplicate close submissions
            # from being treated as a new order by an exchange.
            close_client_order_id = str(
                prior_exit_metadata.get("pending_close_client_order_id") or ""
            ).strip()
            if not close_client_order_id:
                close_identity = "|".join((
                    str(position.position_id),
                    format(original_total_qty, ".16g"),
                    format(cumulative_closed_qty, ".16g"),
                    format(current_quantity, ".16g"),
                ))
                close_client_order_id = "TM-CLOSE-" + hashlib.sha256(
                    close_identity.encode("utf-8")
                ).hexdigest()[:24]
                prior_exit_metadata["pending_close_client_order_id"] = close_client_order_id
                position.exit_metadata = dict(prior_exit_metadata)
                self.repository.update(position)

            outcome=self.execution_gateway.close_spot(
                symbol=position.symbol,
                quantity=position.quantity,
                client_order_id=close_client_order_id,
                execution_price=requested_exit_price if protected_exit else None,
            )
            if not outcome.success:
                return None
            try:
                executed_quantity = float(outcome.executed_quantity)
                exit_price = float(outcome.average_price)
                commission = float(outcome.commission or 0.0)
            except (TypeError, ValueError):
                return None
            if (
                not math.isfinite(executed_quantity) or executed_quantity <= 0
                or not math.isfinite(exit_price) or exit_price <= 0
            ):
                return None
            if not math.isfinite(commission) or commission < 0:
                return None
            commission_estimated = commission <= 0
            if commission_estimated:
                commission = 0.0
            quantity_tolerance = max(1e-12, current_quantity * 1e-9)
            if executed_quantity > current_quantity + quantity_tolerance:
                return None
            # Do not clear the persisted id until the successful fill has been
            # validated. If post-fill accounting fails, the next reconciliation
            # attempt must still address the same exchange order idempotently.
            prior_exit_metadata.pop("pending_close_client_order_id", None)
            executed_qty = (
                current_quantity
                if current_quantity - executed_quantity <= quantity_tolerance
                else executed_quantity
            )
            outcome_metadata = getattr(outcome, "metadata", {}) or {}

            if executed_qty < current_quantity:
                entry_fee = position.entry_fee
                if not position.metadata.get("entry_fee_is_actual"):
                    fee_rate = getattr(calculator, "entry_fee_rate", None)
                    if fee_rate is not None:
                        entry_fee = original_total_qty * position.entry_price * float(fee_rate)
                partial_gross = (exit_price - position.entry_price) * executed_qty
                partial_exit_fee = (
                    commission
                    if commission > 0
                    else executed_qty * exit_price * calculator.exit_fee_rate
                )
                gross_total = position.gross_pnl + partial_gross
                exit_fee_total = position.exit_fee + partial_exit_fee
                fees_total = entry_fee + exit_fee_total
                realized_total = gross_total - fees_total
                if not all(math.isfinite(value) for value in (
                    entry_fee, partial_gross, partial_exit_fee,
                    gross_total, exit_fee_total, fees_total, realized_total,
                )):
                    return None

                position.entry_fee = entry_fee
                position.gross_pnl = gross_total
                position.exit_fee = exit_fee_total
                position.total_fees = fees_total
                position.realized_pnl = realized_total
                position.quantity = current_quantity - executed_qty
                position.current_price = exit_price
                partial_records = list(prior_exit_metadata.get("partial_exit_records", []))
                partial_fill_record = {
                    "quantity": executed_qty,
                    "price": exit_price,
                    "gross_pnl": partial_gross,
                    "commission": partial_exit_fee,
                    "commission_estimated": commission_estimated or commission == 0.0,
                    "closed_at": time.time(),
                    "order_id": outcome.exchange_order_id,
                }
                partial_records.append(partial_fill_record)
                raw_fill_records = prior_exit_metadata.get("exit_fill_records")
                if not isinstance(raw_fill_records, list):
                    raw_fill_records = prior_exit_metadata.get("partial_exit_records", [])
                exit_fill_records = (
                    list(raw_fill_records) if isinstance(raw_fill_records, list) else []
                )
                exit_fill_records.append(dict(partial_fill_record))
                partial_fill_history_complete = False
                partial_weighted_average_exit_price = None
                try:
                    numeric_partial_fills = []
                    for fill in exit_fill_records:
                        if not isinstance(fill, dict):
                            raise ValueError("invalid partial exit fill record")
                        values = {
                            "quantity": float(fill["quantity"]),
                            "price": float(fill["price"]),
                            "gross_pnl": float(fill["gross_pnl"]),
                            "commission": float(fill["commission"]),
                        }
                        if (
                            not all(math.isfinite(value) for value in values.values())
                            or values["quantity"] <= 0
                            or values["price"] <= 0
                            or values["commission"] < 0
                        ):
                            raise ValueError("invalid partial exit fill values")
                        numeric_partial_fills.append(values)
                    recorded_quantity = math.fsum(
                        fill["quantity"] for fill in numeric_partial_fills
                    )
                    recorded_gross = math.fsum(
                        fill["gross_pnl"] for fill in numeric_partial_fills
                    )
                    recorded_fees = math.fsum(
                        fill["commission"] for fill in numeric_partial_fills
                    )
                    recorded_weighted_price = (
                        math.fsum(
                            fill["quantity"] * fill["price"]
                            for fill in numeric_partial_fills
                        ) / recorded_quantity
                        if recorded_quantity > 0 else math.nan
                    )
                    partial_fill_history_complete = (
                        math.isfinite(recorded_quantity)
                        and math.isfinite(recorded_gross)
                        and math.isfinite(recorded_fees)
                        and math.isfinite(recorded_weighted_price)
                        and math.isclose(
                            recorded_quantity, cumulative_closed_qty + executed_qty,
                            rel_tol=1e-9, abs_tol=1e-8,
                        )
                        and math.isclose(
                            recorded_gross, gross_total,
                            rel_tol=1e-9, abs_tol=1e-8,
                        )
                        and math.isclose(
                            recorded_fees, exit_fee_total,
                            rel_tol=1e-9, abs_tol=1e-8,
                        )
                    )
                    if partial_fill_history_complete:
                        partial_weighted_average_exit_price = recorded_weighted_price
                except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
                    partial_fill_history_complete = False
                    partial_weighted_average_exit_price = None
                position.exit_metadata = {
                    **prior_exit_metadata,
                    "partial_exit_quantity": executed_qty,
                    "partial_exit_price": exit_price,
                    "partial_exit_time": time.time(),
                    "execution_order_id": outcome.exchange_order_id,
                    "partial_exit_records": partial_records,
                    "exit_fill_records": exit_fill_records,
                    "exit_fill_history_complete": partial_fill_history_complete,
                    "partial_weighted_average_exit_price": partial_weighted_average_exit_price,
                    "original_quantity": original_total_qty,
                    "cumulative_closed_quantity": cumulative_closed_qty + executed_qty,
                }
                if "paper_cash_after" in outcome_metadata:
                    position.exit_metadata["paper_cash_after"] = float(outcome_metadata["paper_cash_after"])
                position.status = PositionStatus.OPEN
                self.repository.update(position)
                return position

            # Calculate the final tranche before mutating lifecycle state so an
            # overflow or invalid calculation cannot leave a half-closed record.
            result = calculator.calculate(position, exit_price)
            entry_fee = position.entry_fee
            if not position.metadata.get("entry_fee_is_actual"):
                fee_rate = getattr(calculator, "entry_fee_rate", None)
                if fee_rate is not None:
                    entry_fee = original_total_qty * position.entry_price * float(fee_rate)
                else:
                    entry_fee = float(getattr(result, "entry_fee", position.entry_fee))
            final_exit_fee = commission if commission > 0 else result.exit_fee
            gross_total = position.gross_pnl + result.gross_pnl
            exit_fee_total = position.exit_fee + final_exit_fee
            fees_total = entry_fee + exit_fee_total
            realized_total = gross_total - fees_total
            if not all(math.isfinite(value) for value in (
                entry_fee, final_exit_fee, gross_total, exit_fee_total, fees_total, realized_total,
            )):
                return None

            raw_fill_records = prior_exit_metadata.get("exit_fill_records")
            if not isinstance(raw_fill_records, list):
                raw_fill_records = prior_exit_metadata.get("partial_exit_records", [])
            exit_fill_records = (
                list(raw_fill_records) if isinstance(raw_fill_records, list) else []
            )
            exit_fill_records.append({
                "quantity": executed_qty,
                "price": exit_price,
                "gross_pnl": result.gross_pnl,
                "commission": final_exit_fee,
                "commission_estimated": commission_estimated or commission == 0.0,
                "closed_at": time.time(),
                "order_id": outcome.exchange_order_id,
            })
            # Keep the last execution price in exit_price; separately record
            # a weighted trade-level price only when every fill reconciles.
            exit_fill_history_complete = False
            weighted_average_exit_price = None
            try:
                numeric_fills = []
                for fill in exit_fill_records:
                    if not isinstance(fill, dict):
                        raise ValueError("invalid exit fill record")
                    values = {
                        "quantity": float(fill["quantity"]),
                        "price": float(fill["price"]),
                        "gross_pnl": float(fill["gross_pnl"]),
                        "commission": float(fill["commission"]),
                    }
                    if (
                        not all(math.isfinite(value) for value in values.values())
                        or values["quantity"] <= 0
                        or values["price"] <= 0
                        or values["commission"] < 0
                    ):
                        raise ValueError("invalid numeric exit fill record")
                    numeric_fills.append(values)
                recorded_fill_quantity = math.fsum(fill["quantity"] for fill in numeric_fills)
                recorded_fill_gross = math.fsum(fill["gross_pnl"] for fill in numeric_fills)
                recorded_fill_fees = math.fsum(fill["commission"] for fill in numeric_fills)
                recorded_weighted_exit = (
                    math.fsum(
                        fill["quantity"] * fill["price"] for fill in numeric_fills
                    ) / recorded_fill_quantity
                    if recorded_fill_quantity > 0 else math.nan
                )
                exit_fill_history_complete = (
                    math.isfinite(recorded_fill_quantity)
                    and math.isfinite(recorded_fill_gross)
                    and math.isfinite(recorded_fill_fees)
                    and math.isfinite(recorded_weighted_exit)
                    and math.isclose(
                        recorded_fill_quantity, original_total_qty,
                        rel_tol=1e-9, abs_tol=1e-8,
                    )
                    and math.isclose(
                        recorded_fill_gross, gross_total,
                        rel_tol=1e-9, abs_tol=1e-8,
                    )
                    and math.isclose(
                        recorded_fill_fees, exit_fee_total,
                        rel_tol=1e-9, abs_tol=1e-8,
                    )
                )
                if exit_fill_history_complete:
                    weighted_average_exit_price = recorded_weighted_exit
            except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
                exit_fill_history_complete = False
                weighted_average_exit_price = None

            reason_map={PositionExitReason.STOP_LOSS:PositionCloseReason.STOP_LOSS,PositionExitReason.TAKE_PROFIT:PositionCloseReason.TAKE_PROFIT,
                        PositionExitReason.TRAILING_STOP:PositionCloseReason.TRAILING_STOP,PositionExitReason.BREAK_EVEN:PositionCloseReason.BREAK_EVEN,
                        PositionExitReason.REVIEW_REQUIRED:PositionCloseReason.REVIEW_EXIT,PositionExitReason.RECOVERY_FAILED:PositionCloseReason.RECOVERY_FAILED}
            position.status=PositionStatus.CLOSED
            position.closed_at=time.time()
            position.current_price=exit_price
            position.close_reason=reason_map.get(decision.reason,PositionCloseReason.MANUAL)
            position.entry_fee = entry_fee
            position.gross_pnl = gross_total
            position.exit_fee = exit_fee_total
            position.total_fees = fees_total
            position.realized_pnl = realized_total
            # Closed-position history represents the full original trade size,
            # not just the final remaining tranche after partial exits.
            position.quantity = original_total_qty
            position.metadata["entry_fee_is_actual"] = bool(position.metadata.get("entry_fee_is_actual"))
            existing_trace = dict(position.metadata.get("exit_decision_trace", {}))
            existing_trace.update({
                "execution_outcome": "CLOSED",
                "close_reason": position.close_reason.name,
                "exit_price": exit_price,
                "realized_pnl": position.realized_pnl,
                "fees": position.total_fees,
                "closed_at": position.closed_at,
            })
            position.metadata["exit_decision_trace"] = existing_trace
            position.exit_metadata = {
                **prior_exit_metadata,
                "exit_price": exit_price,
                "exit_reason": decision.reason.name,
                "exit_message": decision.message,
                "exit_time": time.time(),
                "exchange_order_id": outcome.exchange_order_id,
                "executed_quantity": executed_qty,
                "commission": commission,
                "commission_estimated": commission_estimated or commission == 0.0,
                "cumulative_closed_quantity": cumulative_closed_qty + executed_qty,
                "exit_fill_records": exit_fill_records,
                "exit_fill_history_complete": exit_fill_history_complete,
                "weighted_average_exit_price": weighted_average_exit_price,
                "max_profit_percent": position.max_profit_percent,
                "max_drawdown_percent": position.max_drawdown_percent,
            }
            if "paper_cash_after" in outcome_metadata:
                position.exit_metadata["paper_cash_after"] = float(outcome_metadata["paper_cash_after"])
            self.repository.update(position)
            if self.history_service is not None:
                self.history_service.record_closed_position(position)
            return position

    def execute_review_decision(self, position_id: str, should_exit: bool,
                                calculator: PositionCalculator) -> Optional[Position]:
        with self._lock:
            position=self.repository.get(position_id)
            if not position or position.status!=PositionStatus.REVIEW_REQUIRED:return None
            if should_exit:
                decision=PositionExitDecision(True,PositionExitReason.REVIEW_REQUIRED,position.current_price,"Exit after review")
                return self.execute_exit_decision(position_id,decision,calculator)
            position.status=PositionStatus.HOLD;position.entered_hold_at=time.time();position.review_required_at=None
            self.repository.update(position);return position

    def has_position(self,symbol:str)->bool:
        return any(p.symbol==symbol and p.status in {PositionStatus.OPEN,PositionStatus.HOLD,PositionStatus.REVIEW_REQUIRED} for p in self.repository.get_by_symbol(symbol))
    def get_symbol_positions(self,symbol:str)->List[Position]: return self.repository.get_by_symbol(symbol)
    def clear(self)->None:self.repository.clear()
