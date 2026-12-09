from __future__ import annotations

from core.binance_reconciliation import AccountLocalPositionView, LocalPositionView
from core.binance_startup_reconciliation import BinanceStartupReconciliation


class FakeClient:
    def __init__(self, balances, orders_by_symbol):
        self.balances = balances
        self.orders_by_symbol = orders_by_symbol
        self.calls = []

    def get_account(self):
        self.calls.append("account")
        return {"balances": self.balances}

    def get_open_orders(self, *, symbol):
        self.calls.append(("orders", symbol))
        return list(self.orders_by_symbol.get(symbol, []))

    # Match the read-only snapshot interface consumed by
    # BinanceStartupReconciliation while preserving the fake's existing
    # low-level methods and call tracking.
    def get_account_snapshot(self):
        return self.get_account()

    def get_open_orders_snapshot(self, symbol):
        return self.get_open_orders(symbol=symbol)


def protection_order(qty="10", stop="0.2161"):
    return {
        "side": "SELL", "status": "NEW", "type": "STOP_LOSS_LIMIT",
        "origQty": qty, "stopPrice": stop,
    }


def position(symbol="ADAUSDT", quantity=10.0):
    return LocalPositionView(symbol=symbol, quantity=quantity, position_id="p1")


def test_matching_exchange_position_and_protection_is_safe():
    client = FakeClient(
        [{"asset": "ADA", "free": "10", "locked": "0"}],
        {"ADAUSDT": [protection_order()]},
    )
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([position()])
    assert snapshot.result.safe_to_resume is True
    assert snapshot.result.issues == ()
    assert client.calls == ["account", ("orders", "ADAUSDT")]


def test_exchange_asset_without_local_position_blocks_as_orphan():
    client = FakeClient(
        [{"asset": "ADA", "free": "10", "locked": "0"}],
        {},
    )
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([])
    assert snapshot.result.safe_to_resume is False
    assert snapshot.result.has_orphans is True
    assert snapshot.result.issues[0].symbol == "ADAUSDT"


def test_untracked_exchange_asset_is_ignored():
    client = FakeClient(
        [{"asset": "DOGE", "free": "10", "locked": "0"}, {"asset": "USDT", "free": "100", "locked": "0"}],
        {},
    )
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([])
    assert snapshot.result.safe_to_resume is True
    assert snapshot.exchange_assets == ()


def test_local_position_missing_exchange_balance_blocks():
    client = FakeClient([], {"ADAUSDT": [protection_order()]})
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([position()])
    assert snapshot.result.safe_to_resume is False
    assert snapshot.result.issues[0].code == "LOCAL_POSITION_MISSING_ON_EXCHANGE"


def test_local_position_without_protection_blocks():
    client = FakeClient(
        [{"asset": "ADA", "free": "10", "locked": "0"}],
        {"ADAUSDT": []},
    )
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([position()])
    assert snapshot.result.safe_to_resume is False
    assert snapshot.result.has_unprotected is True


def test_exchange_quantity_mismatch_blocks():
    client = FakeClient(
        [{"asset": "ADA", "free": "9", "locked": "0"}],
        {"ADAUSDT": [protection_order(qty="10")]},
    )
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([position(quantity=10.0)])
    assert snapshot.result.safe_to_resume is False
    assert any(i.code == "EXCHANGE_QUANTITY_MISMATCH" for i in snapshot.result.issues)


def test_quantity_within_tolerance_is_safe():
    client = FakeClient(
        [{"asset": "ADA", "free": "10.000000005", "locked": "0"}],
        {"ADAUSDT": [protection_order()]},
    )
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([position(quantity=10.0)])
    assert snapshot.result.safe_to_resume is True


def test_dust_balance_does_not_create_orphan():
    client = FakeClient(
        [{"asset": "ADA", "free": "0.0000000000001", "locked": "0"}],
        {},
    )
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([])
    assert snapshot.result.safe_to_resume is True
    assert snapshot.result.issues == ()


def test_locked_balance_counts_as_owned_quantity():
    client = FakeClient(
        [{"asset": "ADA", "free": "4", "locked": "6"}],
        {"ADAUSDT": [protection_order()]},
    )
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([position()])
    assert snapshot.result.safe_to_resume is True
    assert snapshot.exchange_assets[0].quantity == 10.0



def test_account_replica_startup_reconciliation_is_account_and_position_scoped():
    client = FakeClient(
        [{"asset": "ADA", "free": "10", "locked": "0"}],
        {"ADAUSDT": [protection_order()]},
    )
    local = [
        AccountLocalPositionView(
            account_id="acct-1",
            position_id="pos-1",
            master_position_id="master-1",
            user_position_id="user-pos-1",
            symbol="ADAUSDT",
            quantity=10.0,
            stop_price=0.2161,
        )
    ]
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile_account_replica(
        "acct-1", local
    )
    assert snapshot.result.safe_to_resume is True
    assert snapshot.active_protection_by_position_id == {"user-pos-1": True}
    assert client.calls == ["account", ("orders", "ADAUSDT")]


def test_account_replica_startup_scope_mismatch_blocks_resume():
    client = FakeClient(
        [{"asset": "ADA", "free": "10", "locked": "0"}],
        {"ADAUSDT": [protection_order()]},
    )
    local = [
        AccountLocalPositionView(
            account_id="acct-2",
            position_id="pos-1",
            master_position_id="master-1",
            user_position_id="user-pos-1",
            symbol="ADAUSDT",
            quantity=10.0,
            stop_price=0.2161,
        )
    ]
    snapshot = BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile_account_replica(
        "acct-1", local
    )
    assert snapshot.result.safe_to_resume is False
    assert any(i.code == "ACCOUNT_SCOPE_MISMATCH" for i in snapshot.result.issues)

import pytest


@pytest.mark.parametrize("field,value", [
    ("free", "NaN"),
    ("locked", "Infinity"),
    ("free", "-1"),
    ("locked", "-0.5"),
])
def test_startup_reconciliation_rejects_non_finite_or_negative_exchange_balances(field, value):
    row = {"asset": "ADA", "free": "10", "locked": "0"}
    row[field] = value
    client = FakeClient([row], {})
    with pytest.raises(ValueError, match="finite and non-negative"):
        BinanceStartupReconciliation(client, ["ADAUSDT"]).reconcile([])
