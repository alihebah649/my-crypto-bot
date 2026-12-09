import math

from core.portfolio_engine import PortfolioState


class PortfolioExposure:
    """
    مسؤول عن حساب وإدارة التعرض الحالي للمحفظة.
    """

    def __init__(self, portfolio: PortfolioState):
        self.portfolio = portfolio

    # ---------------------------------------------------------

    def current_exposure(self) -> float:
        """
        إجمالي قيمة جميع المراكز المفتوحة.
        """

        exposure = 0.0

        for position in self.portfolio.open_positions.values():
            if not position.is_open:
                continue
            try:
                quantity = float(position.quantity)
                entry_price = float(position.entry_price)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("open position exposure must be finite") from exc
            if (
                not math.isfinite(quantity) or quantity <= 0
                or not math.isfinite(entry_price) or entry_price <= 0
            ):
                raise ValueError("open position exposure must be finite and positive")
            exposure += quantity * entry_price
            if not math.isfinite(exposure):
                raise ValueError("portfolio exposure overflowed")
        return exposure

    # ---------------------------------------------------------

    def position_value(self, symbol: str) -> float:

        if symbol not in self.portfolio.open_positions:
            return 0.0

        p = self.portfolio.open_positions[symbol]

        if not p.is_open:
            return 0.0

        try:
            quantity = float(p.quantity)
            entry_price = float(p.entry_price)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("position value must be finite") from exc
        value = quantity * entry_price
        if not math.isfinite(quantity) or not math.isfinite(entry_price) or not math.isfinite(value):
            raise ValueError("position value must be finite")
        if quantity < 0 or entry_price < 0 or value < 0:
            raise ValueError("position value must be non-negative")
        return value

    # ---------------------------------------------------------

    def open_positions_count(self) -> int:

        return sum(
            1
            for p in self.portfolio.open_positions.values()
            if p.is_open
        )

    # ---------------------------------------------------------

    def has_position(self, symbol: str) -> bool:

        if symbol not in self.portfolio.open_positions:
            return False

        return self.portfolio.open_positions[symbol].is_open
