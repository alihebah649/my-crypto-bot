from __future__ import annotations

import pytest

from core.execution_models import OrderSide
from core.trade_replication import (
    MasterTradeIntent,
    ReplicaInstruction,
    ReplicationAction,
)


def test_master_close_intent_rejects_buy_side():
    with pytest.raises(ValueError, match="CLOSE intent must use SELL side"):
        MasterTradeIntent.close(
            symbol="BTCUSDT",
            side=OrderSide.BUY,
            reference_capital=1000.0,
        )


def test_replica_close_instruction_rejects_buy_side():
    with pytest.raises(ValueError, match="CLOSE replica instruction must use SELL side"):
        ReplicaInstruction(
            intent_id="INTENT-CLOSE-BUY",
            connection_id="paper-account",
            symbol="BTCUSDT",
            side=OrderSide.BUY,
            action=ReplicationAction.CLOSE,
            close_fraction=1.0,
        )


def test_master_close_intent_preserves_sell_default():
    intent = MasterTradeIntent.close(symbol="BTCUSDT")
    assert intent.side is OrderSide.SELL
