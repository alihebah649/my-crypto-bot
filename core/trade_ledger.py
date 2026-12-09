from dataclasses import asdict
from datetime import datetime
from math import fsum, isfinite
from typing import List, Optional
import csv
import json

from core.models import ClosedTrade


class TradeLedger:
    """
    يحتفظ بجميع الصفقات المغلقة
    ويحسب الإحصائيات الأساسية للبوت.
    """

    def __init__(self):
        self.closed_trades: List[ClosedTrade] = []

    def _validated_trades(self) -> List[ClosedTrade]:
        for trade in self.closed_trades:
            if not isinstance(trade, ClosedTrade):
                raise TypeError("trade ledger contains a non-ClosedTrade record")
            # ClosedTrade remains mutable for compatibility. Re-run its
            # invariant before every accounting or export boundary.
            trade.__post_init__()
        return self.closed_trades

    # ==========================================================
    # إضافة صفقة
    # ==========================================================

    def add_trade(
        self,
        trade: ClosedTrade | None = None,
        **fields,
    ) -> ClosedTrade:
        if trade is None:
            trade = ClosedTrade(**fields)
        elif fields:
            raise TypeError("add_trade accepts either a ClosedTrade or keyword fields, not both")
        if not isinstance(trade, ClosedTrade):
            raise TypeError("trade must be a ClosedTrade")
        trade.__post_init__()
        self.closed_trades.append(trade)
        return trade

    # ==========================================================
    # عدد الصفقات
    # ==========================================================

    def total_trades(self) -> int:
        return len(self._validated_trades())

    # ==========================================================
    # إجمالي الربح
    # ==========================================================

    def total_net_profit(self) -> float:
        value = fsum(trade.net_profit for trade in self._validated_trades())
        if not isfinite(value):
            raise ValueError("trade ledger net profit overflowed")
        return value

    # ==========================================================
    # إجمالي الرسوم
    # ==========================================================

    def total_fees(self) -> float:
        value = fsum(trade.fees for trade in self._validated_trades())
        if not isfinite(value):
            raise ValueError("trade ledger fees overflowed")
        return value

    # ==========================================================
    # الصفقات الرابحة
    # ==========================================================

    def winning_trades(self) -> int:
        return sum(
            1
            for trade in self._validated_trades()
            if trade.net_profit > 0
        )

    # ==========================================================
    # الصفقات الخاسرة
    # ==========================================================

    def losing_trades(self) -> int:
        return sum(
            1
            for trade in self._validated_trades()
            if trade.net_profit <= 0
        )

    # ==========================================================
    # نسبة النجاح
    # ==========================================================

    def win_rate(self) -> float:
        total = self.total_trades()
        if total == 0:
            return 0.0
        return (
            self.winning_trades()
            / total
        ) * 100

    # ==========================================================
    # أكبر ربح
    # ==========================================================

    def largest_win(self) -> float:
        if not self.closed_trades:
            return 0.0
        return max(
            trade.net_profit
            for trade in self._validated_trades()
        )

    # ==========================================================
    # أكبر خسارة
    # ==========================================================

    def largest_loss(self) -> float:
        if not self.closed_trades:
            return 0.0
        return min(
            trade.net_profit
            for trade in self._validated_trades()
        )

    # ==========================================================
    # متوسط الربح
    # ==========================================================

    def average_win(self) -> float:
        wins = [
            trade.net_profit
            for trade in self._validated_trades()
            if trade.net_profit > 0
        ]
        if not wins:
            return 0.0
        return sum(wins) / len(wins)

    # ==========================================================
    # متوسط الخسارة
    # ==========================================================

    def average_loss(self) -> float:
        losses = [
            trade.net_profit
            for trade in self._validated_trades()
            if trade.net_profit <= 0
        ]
        if not losses:
            return 0.0
        return sum(losses) / len(losses)

    # ==========================================================
    # البحث عن صفقة
    # ==========================================================

    def get_trade(
        self,
        trade_id: str,
    ) -> Optional[ClosedTrade]:
        for trade in self._validated_trades():
            if trade.trade_id == trade_id:
                return trade
        return None

    # ==========================================================
    # تصدير JSON
    # ==========================================================

    def export_json(
        self,
        filename: str,
    ):
        trades = self._validated_trades()
        with open(
            filename,
            "w",
            encoding="utf-8",
        ) as f:
            json.dump(
                [
                    asdict(t)
                    for t in trades
                ],
                f,
                indent=4,
                default=str,
                ensure_ascii=False,
                allow_nan=False,
            )

    # ==========================================================
    # تصدير CSV
    # ==========================================================

    def export_csv(
        self,
        filename: str,
    ):
        trades = self._validated_trades()
        if not trades:
            return
        with open(
            filename,
            "w",
            newline="",
            encoding="utf-8",
        ) as f:
            writer = csv.DictWriter(
                f,
                fieldnames=list(
                    asdict(
                        trades[0]
                    ).keys()
                ),
            )
            writer.writeheader()
            for trade in trades:
                writer.writerow(
                    asdict(trade)
                )

    # ==========================================================
    # حذف جميع الصفقات
    # ==========================================================

    def clear(self):
        self.closed_trades.clear()

    # ==========================================================
    # آخر صفقة
    # ==========================================================

    def last_trade(self) -> Optional[ClosedTrade]:
        trades = self._validated_trades()
        if not trades:
            return None
        return trades[-1]

    # ==========================================================
    # جميع الصفقات
    # ==========================================================

    def all_trades(self) -> List[ClosedTrade]:
        return list(self._validated_trades())
