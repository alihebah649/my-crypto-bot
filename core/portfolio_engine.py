import math
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from core.models import (
    Position,
    PositionStatus,
    PortfolioSnapshot,
    RecoveryState,
)

from core.trade_ledger import (
    TradeLedger,
)


# ==========================================================
# Floating-Point Safety Utilities (Updated Epsilon Layer)
# ==========================================================
EPSILON = 1e-8

def is_zero(x: float) -> bool:
    """Return True only for finite values inside the configured epsilon."""
    try:
        value = float(x)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(value) and abs(value) < EPSILON

def is_positive(x: float) -> bool:
    """Return True only for finite positive values above epsilon."""
    try:
        value = float(x)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(value) and value > EPSILON

def safe_round(x: float) -> float:
    """Round a finite value without permitting NaN/Infinity into accounting."""
    value = float(x)
    if not math.isfinite(value):
        raise ValueError("portfolio accounting values must be finite")
    return round(value, 10)


# ==========================================================
# Portfolio Engine
# ==========================================================

class PortfolioEngine:
    """
    مسؤول عن إدارة المحفظة المالية بالحساب الكامل دون تقريب بيني،
    مع تطبيق رقابة صارمة عبر Epsilon عند الأطراف والمخازن.
    """

    def __init__(self, initial_balance: float):
        try:
            initial_balance = float(initial_balance)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("initial_balance must be finite and non-negative") from exc
        if not math.isfinite(initial_balance) or initial_balance < 0:
            raise ValueError("initial_balance must be finite and non-negative")
        self.initial_balance = initial_balance
        self.balance = self.initial_balance
        self.fee_rate = 0.001  # 0.1%

        self.positions: Dict[str, Position] = {}
        self.trade_ledger = TradeLedger()

        # قفل متكرر الدخول (RLock) لمنع الـ Deadlocks
        self._lock = threading.RLock()

        self.snapshot = PortfolioSnapshot()
        self.snapshot.balance = self.balance
        self.snapshot.free_balance = self.balance
        self.snapshot.equity = self.balance
        self.snapshot.invested = 0.0
        self.snapshot.unrealized_profit = 0.0
        self.snapshot.realized_profit = 0.0

        try:
            self.snapshot.market_value = 0.0
        except AttributeError:
            pass

    # ==========================================================
    # Helper: Validate and Clean Balance (Strict Monitoring)
    # ==========================================================
    def _validate_and_clean_balance(self):
        """
        فحص ومعالجة الأرصدة عند تخزينها:
        1. إذا نزل الرصيد تحت الصفر وتجاوز EPSILON -> استثناء فوري.
        2. إذا كان قريباً جداً من الصفر -> تصفير لحسم الكسر الثنائي.
        """
        if not all(math.isfinite(float(value)) for value in (
            self.snapshot.balance, self.snapshot.free_balance
        )):
            raise RuntimeError("Critical Accounting Error: Non-finite balance detected.")
        if self.snapshot.balance < -EPSILON:
            raise RuntimeError(
                f"Critical Accounting Error: Negative balance detected ({self.snapshot.balance})."
            )
        if is_zero(self.snapshot.balance):
            self.snapshot.balance = 0.0

        if self.snapshot.free_balance < -EPSILON:
            raise RuntimeError(
                f"Critical Accounting Error: Negative free balance detected ({self.snapshot.free_balance})."
            )
        if is_zero(self.snapshot.free_balance):
            self.snapshot.free_balance = 0.0

        # تقريب خفيف للتخزين الداخلي فقط (10 خانات) لمنع تراكم الـ jitter
        self.snapshot.balance = safe_round(self.snapshot.balance)
        self.snapshot.free_balance = safe_round(self.snapshot.free_balance)

    # ==========================================================
    # Position Exists / Get
    # ==========================================================
    def has_position(self, symbol: str) -> bool:
        with self._lock:
            return symbol in self.positions

    def get_position(self, symbol: str) -> Optional[Position]:
        with self._lock:
            return self.positions.get(symbol)

    # ==========================================================
    # Add Position
    # ==========================================================
    def open_position(self, position: Position):
        if not is_positive(position.entry_price) or not is_positive(position.quantity):
            raise ValueError("Entry price and quantity must be finite and greater than zero.")
        entry_price = float(position.entry_price)
        quantity = float(position.quantity)

        with self._lock:
            if position.symbol in self.positions:
                raise ValueError(f"Position for symbol '{position.symbol}' already exists.")

            # Preserve the existing fee and sizing formula, but validate every
            # derived value before mutating portfolio state.
            if not math.isfinite(float(self.snapshot.free_balance)) or self.snapshot.free_balance < 0:
                raise RuntimeError("Portfolio free balance is invalid.")
            entry_fee = entry_price * quantity * self.fee_rate
            cost = entry_price * quantity
            total_required = cost + entry_fee
            if not all(math.isfinite(value) for value in (entry_fee, cost, total_required)):
                raise ValueError("Position cost calculation overflowed.")

            if total_required > self.snapshot.free_balance:
                raise ValueError("Insufficient balance including entry fees.")

            self.positions[position.symbol] = position

            position.entry_price = entry_price
            position.quantity = quantity
            position.runtime.remaining_quantity = quantity
            position.runtime.average_entry_price = entry_price
            position.runtime.highest_price_seen = position.entry_price
            position.runtime.last_price = position.entry_price
            position.fees_paid = entry_fee
            position.runtime.metadata.update({
                "accounting_version": 1,
                "initial_quantity": quantity,
                "entry_fee_remaining": entry_fee,
                "realized_entry_fees": 0.0,
                "realized_exit_fees": 0.0,
                "realized_gross_profit": 0.0,
                "fill_details": [],
                "fill_details_complete": True,
            })
            position.runtime.entry_completed = True
            position.runtime.last_update = datetime.now(timezone.utc)

            self.snapshot.open_positions += 1

            self.snapshot.balance -= total_required
            self.snapshot.free_balance -= total_required
            
            self._validate_and_clean_balance()
            self.update_snapshot_unlocked()

            return position

    # ==========================================================
    # Remove Position (Private & Unlocked)
    # ==========================================================
    def _remove_position_unlocked(self, symbol: str):
        if symbol not in self.positions:
            return None

        position = self.positions.pop(symbol)
        self.snapshot.open_positions = max(0, self.snapshot.open_positions - 1)
        self.snapshot.closed_positions += 1
        return position

    # ==========================================================
    # Update Position Price
    # ==========================================================
    def update_position_price(self, symbol: str, current_price: float):
        if not is_positive(current_price):
            return
        current_price = float(current_price)

        with self._lock:
            position = self.positions.get(symbol)
            if position is None:
                return

            runtime = position.runtime
            runtime.last_price = current_price
            position.last_update = datetime.now(timezone.utc)

            if current_price > position.highest_price:
                position.highest_price = current_price
                runtime.highest_price_seen = current_price

            # حساب الأرباح غير المحققة بالدقة الكاملة بناءً على الكمية الحقيقية المتبقية
            runtime.unrealized_profit = (current_price - position.entry_price) * runtime.remaining_quantity
            position.unrealized_profit = runtime.unrealized_profit

            if is_positive(position.entry_price):
                profit_percent = ((current_price - position.entry_price) / position.entry_price) * 100
                runtime.highest_profit_percent = max(float(runtime.highest_profit_percent), profit_percent)
                runtime.lowest_profit_percent = min(float(runtime.lowest_profit_percent), profit_percent)

            self.update_snapshot_unlocked()

    # ==========================================================
    # Update Portfolio Snapshot
    # ==========================================================
    def update_snapshot(self):
        with self._lock:
            self.update_snapshot_unlocked()

    def update_snapshot_unlocked(self):
        invested_cost = 0.0
        market_value = 0.0
        unrealized = 0.0
        reserved = 0.0

        for position in self.positions.values():
            try:
                rem_qty = float(position.runtime.remaining_quantity)
                entry_price = float(position.entry_price)
                current_price = float(getattr(position.runtime, "last_price", entry_price))
                unrealized_profit = float(position.unrealized_profit)
            except (TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError("Invalid open-position accounting state.") from exc
            if (
                not all(math.isfinite(value) for value in (
                    rem_qty, entry_price, current_price, unrealized_profit
                ))
                or rem_qty < 0 or entry_price <= 0 or current_price <= 0
            ):
                raise RuntimeError("Non-finite or invalid open-position accounting state.")
            invested_cost += entry_price * rem_qty
            market_value += current_price * rem_qty
            unrealized += unrealized_profit
            if position.recovery_mode:
                reserved += entry_price * rem_qty

        if not all(math.isfinite(value) for value in (
            invested_cost, market_value, unrealized, reserved,
            float(self.snapshot.balance), float(self.snapshot.realized_profit),
        )):
            raise RuntimeError("Portfolio snapshot calculation overflowed.")

        self.snapshot.invested = safe_round(invested_cost)
        self.snapshot.market_value = safe_round(market_value)
        self.snapshot.unrealized_profit = safe_round(unrealized)
        self.snapshot.reserved_for_recovery = safe_round(reserved)
        self.snapshot.equity = safe_round(self.snapshot.balance + market_value)
        self.snapshot.free_balance = self.snapshot.balance if self.snapshot.balance > 0.0 else 0.0
        self.balance = self.snapshot.balance

    # ==========================================================
    # Portfolio Statistics (المخرجات النهائية للواجهة)
    # ==========================================================
    def total_open_positions(self) -> int:
        with self._lock: return len(self.positions)

    def total_invested(self) -> float:
        with self._lock: return safe_round(self.snapshot.invested)

    def total_equity(self) -> float:
        with self._lock: return safe_round(self.snapshot.equity)

    def available_balance(self) -> float:
        with self._lock: return safe_round(self.snapshot.free_balance)

    def unrealized_profit(self) -> float:
        with self._lock: return safe_round(self.snapshot.unrealized_profit)

    def realized_profit(self) -> float:
        with self._lock: return safe_round(self.snapshot.realized_profit)

    # ==========================================================
    # Partial Close
    # ==========================================================
    def _accounting_state(self, position: Position) -> dict:
        """Return validated cumulative accounting state for one open position."""
        metadata = position.runtime.metadata
        if not isinstance(metadata, dict):
            metadata = {}
            position.runtime.metadata = metadata

        try:
            current_quantity = float(position.runtime.remaining_quantity)
            model_quantity = float(position.quantity)
            if current_quantity <= EPSILON and model_quantity > EPSILON:
                current_quantity = model_quantity
                position.runtime.remaining_quantity = current_quantity
            initial_quantity = float(metadata.get("initial_quantity", max(current_quantity, model_quantity)))
            entry_fee_remaining = float(metadata.get("entry_fee_remaining", position.fees_paid))
            realized_entry_fees = float(metadata.get("realized_entry_fees", 0.0))
            realized_exit_fees = float(metadata.get("realized_exit_fees", 0.0))
            realized_gross_profit = float(metadata.get("realized_gross_profit", 0.0))
            fill_details = metadata.get("fill_details", [])
            fill_details_complete = metadata.get("fill_details_complete", True)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError("Position accounting metadata is invalid.") from exc

        values = (
            current_quantity, model_quantity, initial_quantity, entry_fee_remaining,
            realized_entry_fees, realized_exit_fees, realized_gross_profit,
        )
        if not all(math.isfinite(value) for value in values):
            raise RuntimeError("Position accounting metadata contains a non-finite value.")
        if (
            current_quantity < 0 or model_quantity < 0 or initial_quantity <= 0
            or entry_fee_remaining < 0 or realized_entry_fees < 0 or realized_exit_fees < 0
        ):
            raise RuntimeError("Position accounting metadata contains a negative or zero invariant.")
        if not isinstance(fill_details, list) or not isinstance(fill_details_complete, bool):
            raise RuntimeError("Position fill history metadata is invalid.")

        normalized_fills: list[dict[str, Any]] = []
        for fill in fill_details:
            if not isinstance(fill, dict):
                raise RuntimeError("Position fill history contains a non-object record.")
            normalized_fill = dict(fill)
            try:
                for key in ("quantity", "price", "gross_profit", "entry_fee", "exit_fee", "net_profit"):
                    normalized_fill[key] = float(normalized_fill[key])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError("Position fill history contains invalid numeric fields.") from exc
            numeric_fill_values = tuple(
                normalized_fill[key]
                for key in ("quantity", "price", "gross_profit", "entry_fee", "exit_fee", "net_profit")
            )
            if (
                not all(math.isfinite(value) for value in numeric_fill_values)
                or normalized_fill["quantity"] <= 0
                or normalized_fill["price"] <= 0
                or normalized_fill["entry_fee"] < 0
                or normalized_fill["exit_fee"] < 0
            ):
                raise RuntimeError("Position fill history contains non-finite or invalid values.")
            expected_net = (
                normalized_fill["gross_profit"]
                - normalized_fill["entry_fee"]
                - normalized_fill["exit_fee"]
            )
            if not math.isclose(normalized_fill["net_profit"], expected_net, rel_tol=1e-9, abs_tol=1e-8):
                raise RuntimeError("Position fill history has inconsistent net PnL.")
            normalized_fill["filled_at"] = str(normalized_fill.get("filled_at", ""))
            normalized_fills.append(normalized_fill)

        quantity_tolerance = max(EPSILON, initial_quantity * 1e-9)
        if (
            not math.isclose(
                current_quantity, model_quantity,
                rel_tol=1e-9, abs_tol=EPSILON,
            )
            or current_quantity > initial_quantity + quantity_tolerance
        ):
            raise RuntimeError("Position remaining quantity does not reconcile with its original quantity.")

        if fill_details_complete:
            try:
                recorded_quantity = math.fsum(fill["quantity"] for fill in normalized_fills)
                recorded_gross = math.fsum(fill["gross_profit"] for fill in normalized_fills)
                recorded_entry_fees = math.fsum(fill["entry_fee"] for fill in normalized_fills)
                recorded_exit_fees = math.fsum(fill["exit_fee"] for fill in normalized_fills)
            except (OverflowError, ValueError) as exc:
                raise RuntimeError("Position fill history aggregate overflowed.") from exc
            expected_closed_quantity = initial_quantity - current_quantity
            aggregates = (
                recorded_quantity,
                recorded_gross,
                recorded_entry_fees,
                recorded_exit_fees,
            )
            if not all(math.isfinite(value) for value in aggregates):
                raise RuntimeError("Position fill history aggregate is non-finite.")
            if not (
                math.isclose(recorded_quantity, expected_closed_quantity, rel_tol=1e-9, abs_tol=EPSILON)
                and math.isclose(recorded_gross, realized_gross_profit, rel_tol=1e-9, abs_tol=EPSILON)
                and math.isclose(recorded_entry_fees, realized_entry_fees, rel_tol=1e-9, abs_tol=EPSILON)
                and math.isclose(recorded_exit_fees, realized_exit_fees, rel_tol=1e-9, abs_tol=EPSILON)
            ):
                raise RuntimeError(
                    "Position fill history totals do not reconcile with cumulative quantity, PnL and fees."
                )

        state = {
            "initial_quantity": initial_quantity,
            "entry_fee_remaining": entry_fee_remaining,
            "realized_entry_fees": realized_entry_fees,
            "realized_exit_fees": realized_exit_fees,
            "realized_gross_profit": realized_gross_profit,
            "fill_details": normalized_fills,
            "fill_details_complete": fill_details_complete,
        }
        metadata.update({"accounting_version": 1, **state})
        return state

    @staticmethod
    def _legacy_partial_history_missing(position: Position) -> bool:
        metadata = position.runtime.metadata
        if not isinstance(metadata, dict):
            metadata = {}
            position.runtime.metadata = metadata
        has_partial_history = bool(
            getattr(position, "partial_exit_done", False)
            or getattr(position.runtime, "partial_exit_done", False)
        )
        return has_partial_history and (
            metadata.get("accounting_version") != 1
            or "fill_details" not in metadata
            or not isinstance(metadata.get("fill_details"), list)
        )

    @staticmethod
    def _fill_detail(
        quantity: float,
        price: float,
        gross_profit: float,
        entry_fee: float,
        exit_fee: float,
        net_profit: float,
    ) -> dict[str, Any]:
        return {
            "quantity": float(quantity),
            "price": float(price),
            "gross_profit": float(gross_profit),
            "entry_fee": float(entry_fee),
            "exit_fee": float(exit_fee),
            "net_profit": float(net_profit),
            "filled_at": datetime.now(timezone.utc).isoformat(),
        }

    # ==========================================================
    # Partial Close
    # ==========================================================
    def partial_close(self, symbol: str, quantity: float, exit_price: float):
        if not is_positive(quantity) or not is_positive(exit_price):
            return None
        quantity = float(quantity)
        exit_price = float(exit_price)

        with self._lock:
            position = self.positions.get(symbol)
            if position is None:
                return None
            if self._legacy_partial_history_missing(position):
                position.runtime.metadata["accounting_reconciliation_required"] = "LEGACY_PARTIAL_HISTORY_MISSING"
                return None

            state = self._accounting_state(position)
            total_quantity_before_sale = float(position.runtime.remaining_quantity)
            if not is_positive(total_quantity_before_sale):
                return None
            if quantity > total_quantity_before_sale:
                quantity = total_quantity_before_sale
            if quantity >= total_quantity_before_sale - max(EPSILON, total_quantity_before_sale * 1e-9):
                quantity = total_quantity_before_sale

            entry_fee_share = (
                state["entry_fee_remaining"]
                if quantity >= total_quantity_before_sale
                else state["entry_fee_remaining"] * quantity / total_quantity_before_sale
            )
            gross_profit = (exit_price - float(position.entry_price)) * quantity
            exit_fees = exit_price * quantity * self.fee_rate
            net_profit = gross_profit - exit_fees - entry_fee_share
            returned_cash = exit_price * quantity

            new_remaining = total_quantity_before_sale - quantity
            if new_remaining <= max(EPSILON, total_quantity_before_sale * 1e-9):
                new_remaining = 0.0
            new_entry_fee_remaining = max(0.0, state["entry_fee_remaining"] - entry_fee_share)
            new_realized_entry_fees = state["realized_entry_fees"] + entry_fee_share
            new_realized_exit_fees = state["realized_exit_fees"] + exit_fees
            new_realized_gross = state["realized_gross_profit"] + gross_profit
            new_balance = float(self.snapshot.balance) + returned_cash - exit_fees
            new_realized_profit = new_realized_gross - new_realized_entry_fees - new_realized_exit_fees
            new_snapshot_realized_profit = float(self.snapshot.realized_profit) + net_profit
            fill_detail = self._fill_detail(
                quantity, exit_price, gross_profit, entry_fee_share, exit_fees, net_profit
            )
            new_fill_details = [*state["fill_details"], fill_detail]
            if not all(math.isfinite(value) for value in (
                entry_fee_share, gross_profit, exit_fees, net_profit, returned_cash,
                new_remaining, new_entry_fee_remaining, new_realized_entry_fees,
                new_realized_exit_fees, new_realized_gross, new_balance, new_realized_profit,
                new_snapshot_realized_profit,
            )):
                raise RuntimeError("Partial-close accounting overflowed.")
            if new_balance < -EPSILON:
                raise RuntimeError("Partial-close accounting would create a negative cash balance.")

            metadata = position.runtime.metadata
            metadata.update({
                "accounting_version": 1,
                "initial_quantity": state["initial_quantity"],
                "entry_fee_remaining": new_entry_fee_remaining,
                "realized_entry_fees": new_realized_entry_fees,
                "realized_exit_fees": new_realized_exit_fees,
                "realized_gross_profit": new_realized_gross,
                "fill_details": new_fill_details,
                "fill_details_complete": state["fill_details_complete"],
            })
            position.runtime.remaining_quantity = new_remaining
            position.quantity = new_remaining
            position.runtime.realized_profit = new_realized_profit
            position.realized_profit = new_realized_profit
            position.fees_paid = (
                new_realized_entry_fees + new_entry_fee_remaining + new_realized_exit_fees
            )
            position.runtime.average_entry_price = (
                position.entry_price if new_remaining > 0 else 0.0
            )

            if hasattr(position.runtime, "scalp_quantity"):
                position.runtime.scalp_quantity = max(0.0, position.runtime.scalp_quantity - quantity)
            if hasattr(position.runtime, "swing_quantity"):
                position.runtime.swing_quantity = max(0.0, position.runtime.swing_quantity - quantity)

            position.runtime.partial_exit_done = True
            position.partial_exit_done = True
            position.runtime.last_partial_exit_price = exit_price
            position.runtime.last_partial_exit_time = datetime.now(timezone.utc)
            position.runtime.realized_profit = new_realized_profit
            position.last_update = datetime.now(timezone.utc)
            position.runtime.last_update = datetime.now(timezone.utc)

            self.snapshot.balance = new_balance
            self.snapshot.realized_profit = new_snapshot_realized_profit
            self._validate_and_clean_balance()

            if new_remaining == 0.0:
                return self._close_position_unlocked(
                    symbol=symbol,
                    exit_price=exit_price,
                    fees=0.0,
                    exit_reason="FINAL_PARTIAL_EXIT",
                    strategy_version=position.strategy_version,
                    run_id=position.run_id,
                    _already_fully_exited=True,
                )

            self.update_snapshot_unlocked()
            return position

    # ==========================================================
    # Close Position
    # ==========================================================
    def close_position(
        self,
        symbol: str,
        exit_price: float,
        fees: Optional[float] = None,
        exit_reason: str = "MANUAL_CLOSE",
        strategy_version: str = "1.0",
        run_id: str = "default",
    ):
        with self._lock:
            return self._close_position_unlocked(
                symbol, exit_price, fees, exit_reason, strategy_version, run_id
            )

    def _close_position_unlocked(
        self,
        symbol: str,
        exit_price: float,
        fees: Optional[float] = None,
        exit_reason: str = "MANUAL_CLOSE",
        strategy_version: str = "1.0",
        run_id: str = "default",
        *,
        _already_fully_exited: bool = False,
    ):
        if not is_positive(exit_price):
            return None
        exit_price = float(exit_price)
        position = self.positions.get(symbol)
        if position is None:
            return None
        if self._legacy_partial_history_missing(position):
            position.runtime.metadata["accounting_reconciliation_required"] = "LEGACY_PARTIAL_HISTORY_MISSING"
            return None

        state = self._accounting_state(position)
        remaining_quantity = float(position.runtime.remaining_quantity)
        if _already_fully_exited:
            if remaining_quantity > EPSILON:
                raise RuntimeError("Cannot finalize a partially open position as fully exited.")
            final_quantity = 0.0
            final_entry_fee = 0.0
            final_exit_fee = 0.0
            final_gross_profit = 0.0
            final_returned_cash = 0.0
            tranche_net_profit = 0.0
            new_balance = float(self.snapshot.balance)
        else:
            if not is_positive(remaining_quantity):
                return None
            final_quantity = remaining_quantity
            final_entry_fee = state["entry_fee_remaining"]
            if fees is None:
                final_exit_fee = exit_price * final_quantity * self.fee_rate
            else:
                try:
                    final_exit_fee = float(fees)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError("exit fees must be finite and non-negative") from exc
            if not math.isfinite(final_exit_fee) or final_exit_fee < 0:
                raise ValueError("exit fees must be finite and non-negative")
            final_gross_profit = (exit_price - float(position.entry_price)) * final_quantity
            final_returned_cash = exit_price * final_quantity
            tranche_net_profit = final_gross_profit - final_entry_fee - final_exit_fee
            new_balance = float(self.snapshot.balance) + final_returned_cash - final_exit_fee

        if _already_fully_exited:
            fill_details = list(state["fill_details"])
            fill_details_complete = state["fill_details_complete"]
        else:
            final_fill = self._fill_detail(
                final_quantity, exit_price, final_gross_profit,
                final_entry_fee, final_exit_fee, tranche_net_profit,
            )
            fill_details = [*state["fill_details"], final_fill]
            fill_details_complete = state["fill_details_complete"]

        total_gross_profit = state["realized_gross_profit"] + final_gross_profit
        total_entry_fees = state["realized_entry_fees"] + final_entry_fee
        total_exit_fees = state["realized_exit_fees"] + final_exit_fee
        total_final_fees = total_entry_fees + total_exit_fees
        total_net_profit = total_gross_profit - total_final_fees
        if not all(math.isfinite(value) for value in (
            final_quantity, final_entry_fee, final_exit_fee, final_gross_profit,
            final_returned_cash, tranche_net_profit, new_balance, total_gross_profit,
            total_entry_fees, total_exit_fees, total_final_fees, total_net_profit,
        )):
            raise RuntimeError("Final-close accounting overflowed.")
        if new_balance < -EPSILON:
            raise RuntimeError("Final close would create a negative cash balance.")

        try:
            current_snapshot_realized = float(self.snapshot.realized_profit)
            new_snapshot_realized_profit = (
                current_snapshot_realized if _already_fully_exited
                else current_snapshot_realized + tranche_net_profit
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError("Portfolio realized PnL state is invalid.") from exc
        if not math.isfinite(current_snapshot_realized) or not math.isfinite(new_snapshot_realized_profit):
            raise RuntimeError("Final-close realized PnL would become non-finite.")

        weighted_exit_price = exit_price
        if fill_details_complete:
            try:
                filled_quantity = math.fsum(float(fill["quantity"]) for fill in fill_details)
                weighted_exit_price = (
                    math.fsum(float(fill["quantity"]) * float(fill["price"]) for fill in fill_details)
                    / state["initial_quantity"]
                )
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError("Final-close fill history cannot be reconciled.") from exc
            if (
                not math.isfinite(filled_quantity)
                or not math.isfinite(weighted_exit_price)
                or not math.isclose(
                    filled_quantity, state["initial_quantity"], rel_tol=1e-9, abs_tol=1e-8
                )
            ):
                raise RuntimeError("Final-close fill quantities do not reconcile with the initial position.")

        # Construct/validate the ledger record before removing the live position.
        from core.models import ClosedTrade
        closed_trade = ClosedTrade(
            symbol=position.symbol,
            entry_time=position.entry_time,
            exit_time=datetime.now(timezone.utc),
            entry_price=float(position.entry_price),
            exit_price=weighted_exit_price,
            quantity=state["initial_quantity"],
            gross_profit=total_gross_profit,
            fees=total_final_fees,
            net_profit=total_net_profit,
            exit_reason=exit_reason,
            strategy_version=strategy_version,
            run_id=run_id,
            fill_details=fill_details,
            fill_details_complete=fill_details_complete,
        )

        if not _already_fully_exited:
            self.snapshot.balance = new_balance
            self.snapshot.realized_profit = new_snapshot_realized_profit
            self._validate_and_clean_balance()

        position = self._remove_position_unlocked(symbol)
        if position is None:
            return None

        position.status = PositionStatus.CLOSED
        if exit_reason in ["STOP_LOSS", "TRAILING_STOP", "BREAK_EVEN"]:
            if hasattr(position, "last_stop_time"):
                position.last_stop_time = datetime.now(timezone.utc).timestamp()

        position.is_open = False
        position.exit_reason = exit_reason
        position.quantity = state["initial_quantity"]
        position.realized_profit = total_net_profit
        position.fees_paid = total_final_fees
        position.runtime.metadata.update({
            "accounting_version": 1,
            "initial_quantity": state["initial_quantity"],
            "entry_fee_remaining": 0.0,
            "realized_entry_fees": total_entry_fees,
            "realized_exit_fees": total_exit_fees,
            "realized_gross_profit": total_gross_profit,
            "fill_details": fill_details,
            "fill_details_complete": fill_details_complete,
        })

        position.runtime.remaining_quantity = 0.0
        position.runtime.unrealized_profit = 0.0
        position.runtime.last_price = exit_price
        position.runtime.break_even_enabled = False
        position.runtime.trailing_enabled = False
        position.runtime.trailing_stop_price = 0.0
        position.runtime.break_even_price = 0.0
        position.runtime.partial_exit_done = False
        position.runtime.average_entry_price = 0.0
        position.runtime.last_partial_exit_price = 0.0
        position.runtime.last_partial_exit_time = None
        position.runtime.entry_completed = True
        position.runtime.exit_completed = True
        position.recovery_mode = False
        if hasattr(position, "recovery_state"):
            position.recovery_state = RecoveryState.FINISHED
        if hasattr(position.runtime, "scalp_quantity"):
            position.runtime.scalp_quantity = 0.0
        if hasattr(position.runtime, "swing_quantity"):
            position.runtime.swing_quantity = 0.0

        self.trade_ledger.add_trade(closed_trade)
        self.update_snapshot_unlocked()
        position.last_update = datetime.now(timezone.utc)
        position.runtime.last_update = datetime.now(timezone.utc)
        return position

    # ==========================================================
    # Portfolio Reset
    # ==========================================================
    def reset(self, clear_history: bool = False):
        with self._lock:
            self.positions.clear()
            self.balance = self.initial_balance

            self.snapshot = PortfolioSnapshot()
            self.snapshot.balance = self.balance
            self.snapshot.free_balance = self.balance
            self.snapshot.equity = self.balance
            self.snapshot.invested = 0.0
            
            try:
                self.snapshot.market_value = 0.0
            except AttributeError:
                pass

            self.snapshot.realized_profit = 0.0
            self.snapshot.unrealized_profit = 0.0
            self.snapshot.open_positions = 0
            self.snapshot.closed_positions = 0
            self.snapshot.reserved_for_recovery = 0.0

            if clear_history:
                self.trade_ledger = TradeLedger()
