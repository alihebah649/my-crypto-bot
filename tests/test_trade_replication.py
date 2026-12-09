import pytest
from core.execution_models import OrderSide
from core.trade_replication import (
    FollowerAccount,
    MasterTradeIntent,
    ReplicationAction,
    TradeReplicationPlanner,
)


def test_open_intent_scales_by_follower_capital():
    intent = MasterTradeIntent.open(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        reference_capital=1000.0,
        target_position_value=50.0,
        reference_entry_price=100.0,
        trade_mode="SCALP",
        intent_id="INTENT-1",
    )
    followers = [
        FollowerAccount("user-20", 350.0),
        FollowerAccount("user-21", 700.0),
    ]

    plans = TradeReplicationPlanner.plan(intent, followers)

    assert [p.target_quote_value for p in plans] == [17.5, 35.0]
    assert all(p.intent_id == "INTENT-1" for p in plans)
    assert all(p.metadata["market_data_scope"] == "SHARED" for p in plans)


def test_disabled_follower_is_not_planned():
    intent = MasterTradeIntent.open(
        symbol="ETHUSDT",
        side=OrderSide.BUY,
        reference_capital=1000.0,
        target_position_value=50.0,
        reference_entry_price=100.0,
    )

    plans = TradeReplicationPlanner.plan(
        intent,
        [
            FollowerAccount("active", 350.0),
            FollowerAccount("disabled", 350.0, enabled=False),
        ],
    )

    assert [p.connection_id for p in plans] == ["active"]


def test_close_intent_copies_fraction_not_master_quantity():
    intent = MasterTradeIntent.close(
        symbol="SOLUSDT",
        close_fraction=1.0,
        intent_id="INTENT-CLOSE",
    )

    plans = TradeReplicationPlanner.plan(
        intent,
        [
            FollowerAccount("user-1", 350.0),
            FollowerAccount("user-2", 5000.0),
        ],
    )

    assert len(plans) == 2
    assert all(p.action is ReplicationAction.CLOSE for p in plans)
    assert all(p.close_fraction == 1.0 for p in plans)
    assert all(p.target_quote_value == 0.0 for p in plans)


def test_planner_does_not_need_market_data_or_exchange_adapter():
    intent = MasterTradeIntent.open(
        symbol="BNBUSDT",
        side=OrderSide.BUY,
        reference_capital=1000.0,
        target_position_value=50.0,
        reference_entry_price=100.0,
    )

    plans = TradeReplicationPlanner.plan(
        intent, [FollowerAccount("user-1", 350.0)]
    )

    assert len(plans) == 1
    assert plans[0].symbol == "BNBUSDT"
    assert plans[0].reference_entry_price == 100.0


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("reference_capital", float("nan")),
        ("reference_capital", float("inf")),
        ("target_position_value", float("nan")),
        ("reference_entry_price", float("inf")),
        ("stop_loss_price", float("nan")),
    ],
)
def test_master_open_intent_rejects_non_finite_financial_fields(field, bad_value):
    values = {
        "symbol": "BTCUSDT",
        "side": OrderSide.BUY,
        "reference_capital": 1000.0,
        "target_position_value": 50.0,
        "reference_entry_price": 100.0,
        "stop_loss_price": 98.0,
    }
    values[field] = bad_value
    with pytest.raises(ValueError, match="finite"):
        MasterTradeIntent.open(**values)


@pytest.mark.parametrize("capital", [float("nan"), float("inf"), -float("inf")])
def test_follower_account_rejects_non_finite_capital_basis(capital):
    with pytest.raises(ValueError, match="finite"):
        FollowerAccount("user-30", capital)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("target_quote_value", float("nan")),
        ("target_quote_value", float("inf")),
        ("reference_entry_price", float("nan")),
        ("stop_loss_price", float("inf")),
    ],
)
def test_replica_instruction_rejects_non_finite_open_fields(field, bad_value):
    from core.trade_replication import ReplicaInstruction

    values = {
        "intent_id": "INTENT-1",
        "connection_id": "user-30",
        "symbol": "BTCUSDT",
        "side": OrderSide.BUY,
        "action": ReplicationAction.OPEN,
        "target_quote_value": 50.0,
        "reference_entry_price": 100.0,
        "stop_loss_price": 98.0,
    }
    values[field] = bad_value
    with pytest.raises(ValueError, match="finite"):
        ReplicaInstruction(**values)


@pytest.mark.parametrize("fraction", [float("nan"), float("inf"), -float("inf")])
def test_close_intent_rejects_non_finite_fraction(fraction):
    with pytest.raises(ValueError, match="finite"):
        MasterTradeIntent.close(symbol="BTCUSDT", close_fraction=fraction)


def test_replication_planner_rejects_overflowed_follower_target_before_execution():
    intent = MasterTradeIntent.open(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        reference_capital=1.0,
        target_position_value=2.0,
        reference_entry_price=100.0,
    )
    follower = FollowerAccount("user-large", 1e308)
    with pytest.raises(ValueError, match="finite"):
        TradeReplicationPlanner.plan(intent, [follower])

@pytest.mark.parametrize("enabled", ["false", "0", 0, 1, None])
def test_follower_account_rejects_non_boolean_enabled(enabled):
    with pytest.raises(ValueError, match="enabled must be a boolean"):
        FollowerAccount("user-typed", 350.0, enabled=enabled)


def test_follower_account_rejects_non_string_connection_id():
    with pytest.raises(ValueError, match="connection_id must be a non-empty string"):
        FollowerAccount(None, 350.0)


def test_follower_account_rejects_boolean_capital_basis():
    with pytest.raises(ValueError, match="capital_basis"):
        FollowerAccount("user-typed", True)

