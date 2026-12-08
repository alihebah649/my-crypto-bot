from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.execution_models import OrderStatus
from trade_manager.models import PositionStatus
from trade_manager.shadow_integration import ShadowTradeManagerRuntime


MARKET = dict(bid=99.99, ask=100.01, spread_percent=0.02, atr=2.0, volume_usdt=1_000_000.0, volatility=0.02, ema100=90.0)


def build_runtime(path: Path) -> ShadowTradeManagerRuntime:
    runtime = ShadowTradeManagerRuntime(initial_cash=1000.0, fee_rate=0.001, persistence_dir=str(path))
    runtime.update_market("BTCUSDT", price=100.0, **MARKET)
    return runtime


def test_runtime_restart_restores_open_position_and_can_continue_exit(tmp_path: Path):
    runtime1 = build_runtime(tmp_path)
    position = runtime1.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None

    runtime2 = build_runtime(tmp_path)
    restored = runtime2.repository.get(position.position_id)
    assert restored is not None
    assert restored.status is PositionStatus.OPEN
    assert restored.quantity > 0
    assert runtime2.last_paper_state_reconciliation["ready_for_entry"] is True
    assert runtime2.last_paper_state_reconciliation["status"] == "RECONCILED"

    runtime2.execution_adapter.market_prices["BTCUSDT"] = 110.0
    closed = runtime2.facade.close_position(restored.position_id, 110.0)

    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert closed.realized_pnl > 0.0
    assert runtime2.execution_adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(0.0)


def test_failed_exit_after_restart_preserves_position_and_ownership(tmp_path: Path):
    runtime1 = build_runtime(tmp_path)
    position = runtime1.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None

    runtime2 = build_runtime(tmp_path)
    restored = runtime2.repository.get(position.position_id)
    assert restored is not None
    owned_before = runtime2.execution_adapter.balance.assets.get("BTCUSDT", 0.0)
    original_pnl = restored.realized_pnl

    def rejected_sell(_request):
        return SimpleNamespace(status=OrderStatus.REJECTED, symbol="BTCUSDT", executed_quantity=0.0,
                               average_price=0.0, exchange_order_id=None, client_order_id=None,
                               fees=SimpleNamespace(total=0.0), message="forced paper sell rejection after restart")

    runtime2.execution_adapter.execute = rejected_sell
    closed = runtime2.facade.close_position(restored.position_id, 110.0)
    final = runtime2.repository.get(restored.position_id)

    assert closed is None
    assert final is not None
    assert final.status is PositionStatus.OPEN
    assert final.quantity == pytest.approx(restored.quantity)
    assert final.realized_pnl == pytest.approx(original_pnl)
    assert runtime2.execution_adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(owned_before)



def test_restart_blocks_new_entry_when_paper_asset_ledger_lost_owned_quantity(tmp_path: Path):
    runtime1 = build_runtime(tmp_path)
    position = runtime1.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None

    paper_state_path = tmp_path / "paper_account.json"
    payload = json.loads(paper_state_path.read_text(encoding="utf-8"))
    payload["assets"]["BTCUSDT"] = 0.0
    paper_state_path.write_text(json.dumps(payload), encoding="utf-8")

    runtime2 = build_runtime(tmp_path)
    assert runtime2.repository.get(position.position_id) is not None
    assert runtime2.last_paper_state_reconciliation["ready_for_entry"] is False
    assert runtime2.last_paper_state_reconciliation["issues"][0]["code"] == (
        "PAPER_POSITION_QUANTITY_MISMATCH"
    )

    orders_before = len(runtime2.execution_adapter.orders)
    result = runtime2.open_position("ETHUSDT", 100.0, 96.0, trade_mode="SCALP")

    assert result is None
    assert len(runtime2.execution_adapter.orders) == orders_before
    trace = runtime2.last_entry_diagnostics["ETHUSDT"]
    assert trace["result"] == "REJECTED_PAPER_STATE_RECONCILIATION"
    assert trace["risk_gateway"] == "NOT_RUN"
    assert trace["execution"] == "NOT_RUN"


def test_restart_blocks_new_entry_when_paper_asset_has_no_active_position(tmp_path: Path):
    runtime1 = build_runtime(tmp_path)
    position = runtime1.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None

    position_state_path = tmp_path / "positions.json"
    payload = json.loads(position_state_path.read_text(encoding="utf-8"))
    payload["positions"] = []
    position_state_path.write_text(json.dumps(payload), encoding="utf-8")

    runtime2 = build_runtime(tmp_path)
    assert runtime2.repository.get_open_positions() == []
    assert runtime2.last_paper_state_reconciliation["ready_for_entry"] is False
    assert any(
        issue["symbol"] == "BTCUSDT"
        and issue["position_quantity"] == 0.0
        and issue["paper_asset_quantity"] > 0.0
        for issue in runtime2.last_paper_state_reconciliation["issues"]
    )

    orders_before = len(runtime2.execution_adapter.orders)
    result = runtime2.open_position("ETHUSDT", 100.0, 96.0, trade_mode="SCALP")

    assert result is None
    assert len(runtime2.execution_adapter.orders) == orders_before
    assert runtime2.last_entry_diagnostics["ETHUSDT"]["result"] == (
        "REJECTED_PAPER_STATE_RECONCILIATION"
    )
