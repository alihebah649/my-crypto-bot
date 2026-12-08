from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.models import ClosedTrade
from core.trade_ledger import TradeLedger


def _trade():
    now = datetime.now(timezone.utc)
    return ClosedTrade(
        symbol="BTCUSDT",
        entry_time=now,
        exit_time=now,
        entry_price=100.0,
        exit_price=101.0,
        quantity=1.0,
        gross_profit=1.0,
        fees=0.2,
        net_profit=0.8,
    )


def test_ledger_revalidates_trade_after_mutation_before_accounting():
    ledger = TradeLedger()
    trade = ledger.add_trade(_trade())
    trade.net_profit = float("nan")

    with pytest.raises(ValueError, match="net_profit must be finite"):
        ledger.total_net_profit()
    with pytest.raises(ValueError, match="net_profit must be finite"):
        ledger.win_rate()


def test_ledger_rejects_mutated_fees_before_export(tmp_path):
    ledger = TradeLedger()
    trade = ledger.add_trade(_trade())
    trade.fees = float("inf")
    path = tmp_path / "trades.json"

    with pytest.raises(ValueError, match="fees must be finite"):
        ledger.export_json(str(path))
    assert not path.exists()


def test_ledger_returns_a_copy_of_its_collection():
    ledger = TradeLedger()
    trade = ledger.add_trade(_trade())
    returned = ledger.all_trades()
    returned.clear()

    assert ledger.total_trades() == 1
    assert ledger.last_trade() is trade


def test_ledger_rejects_total_profit_overflow():
    ledger = TradeLedger()
    now = datetime.now(timezone.utc)
    ledger.add_trade(ClosedTrade(
        symbol="BTCUSDT", entry_time=now, exit_time=now,
        entry_price=1.0, exit_price=1.0, quantity=1.0,
        gross_profit=1e308, fees=0.0, net_profit=1e308,
    ))
    ledger.add_trade(ClosedTrade(
        symbol="ETHUSDT", entry_time=now, exit_time=now,
        entry_price=1.0, exit_price=1.0, quantity=1.0,
        gross_profit=1e308, fees=0.0, net_profit=1e308,
    ))
    with pytest.raises((OverflowError, ValueError)):
        ledger.total_net_profit()

def test_largest_loss_and_last_trade_revalidate_mutable_records():
    ledger = TradeLedger()
    trade = ledger.add_trade(_trade())
    trade.net_profit = float("nan")

    with pytest.raises(ValueError, match="net_profit must be finite"):
        ledger.largest_loss()
    with pytest.raises(ValueError, match="net_profit must be finite"):
        ledger.last_trade()
