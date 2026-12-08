from dataclasses import dataclass
import math


@dataclass
class RiskConfig:
    """
    إعدادات إدارة المخاطر.
    """

    account_balance: float = 10000.0

    risk_per_trade_pct: float = 0.0075

    max_portfolio_exposure_pct: float = 0.25

    atr_stop_multiplier: float = 2.0


class DynamicRiskEngine:
    """
    مسؤول عن:

    • حساب حجم الصفقة
    • إدارة نسبة المخاطرة
    • فحص التعرض الكلي للمحفظة
    """

    def __init__(self, config: RiskConfig):
        if not isinstance(config, RiskConfig):
            raise TypeError("config must be RiskConfig")
        values = {
            "account_balance": config.account_balance,
            "risk_per_trade_pct": config.risk_per_trade_pct,
            "max_portfolio_exposure_pct": config.max_portfolio_exposure_pct,
            "atr_stop_multiplier": config.atr_stop_multiplier,
        }
        for name, raw in values.items():
            try:
                value = float(raw)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{name} must be finite") from exc
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            if name in {"account_balance", "atr_stop_multiplier"} and value <= 0:
                raise ValueError(f"{name} must be positive")
            if name in {"risk_per_trade_pct", "max_portfolio_exposure_pct"} and not 0 < value <= 1:
                raise ValueError(f"{name} must be in (0, 1]")
            setattr(config, name, value)
        self.config = config

    # ---------------------------------------------------------

    def risk_amount(self):

        return (
            self.config.account_balance
            * self.config.risk_per_trade_pct
        )

    # ---------------------------------------------------------

    def calculate_position_size(
        self,
        entry_price: float,
        atr: float
    ) -> float:

        try:
            entry = float(entry_price)
            volatility = float(atr)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if not math.isfinite(entry) or not math.isfinite(volatility) or entry <= 0 or volatility <= 0:
            return 0.0

        stop_distance = volatility * self.config.atr_stop_multiplier
        if not math.isfinite(stop_distance) or stop_distance <= 0:
            return 0.0

        if stop_distance <= 0:
            return 0.0

        shares = self.risk_amount() / stop_distance

        position_value = shares * entry
        return position_value if math.isfinite(position_value) and position_value > 0 else 0.0

    # ---------------------------------------------------------

    def max_allowed_exposure(self):

        return (
            self.config.account_balance
            * self.config.max_portfolio_exposure_pct
        )

    # ---------------------------------------------------------

    def exposure_allowed(
        self,
        current_exposure: float,
        new_position_value: float
    ) -> bool:

        try:
            current = float(current_exposure)
            proposed = float(new_position_value)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(current) or not math.isfinite(proposed) or current < 0 or proposed < 0:
            return False
        total = current + proposed
        maximum = self.max_allowed_exposure()
        return math.isfinite(total) and math.isfinite(maximum) and total <= maximum

    # ---------------------------------------------------------

    def update_balance(
        self,
        new_balance: float
    ):

        try:
            normalized = float(new_balance)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("new_balance must be finite and positive") from exc
        if not math.isfinite(normalized) or normalized <= 0:
            raise ValueError("new_balance must be finite and positive")
        self.config.account_balance = normalized
