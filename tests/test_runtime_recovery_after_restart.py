from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.execution_models import OrderStatus
from trade_manager.models import PositionStatus
from trade_manager.shadow_integration import ShadowTradeManagerRuntime


MARKET = dict(bid=99.99, ask=100.01, spread_percent=0.02, atr=2.0, volume_usdt=1_000_000.0, volatility=0.02, ema100=90.0)


class _MemoryPaperStateStore:
    def __init__(self):
        self.payload = None
        self.history = {}
        self.history_manifest = None
        self.last_error = None
        self.fail_saves = False
        self.fail_history_saves = False
        self.save_count = 0

    def load(self):
        return deepcopy(self.payload)

    def save(self, payload):
        if self.fail_saves:
            self.last_error = "forced Neon write failure"
            return False
        self.payload = deepcopy(dict(payload))
        self.last_error = None
        self.save_count += 1
        return True

    def load_position_history_state(self):
        records = [deepcopy(record) for _, record in sorted(self.history.items())]
        manifest = self.history_manifest
        return {
            "manifest_exists": manifest is not None,
            "complete": bool(manifest and manifest["complete"]),
            "expected_record_count": int(manifest["record_count"]) if manifest else 0,
            "actual_record_count": len(records),
            "records": records,
        }

    def initialize_empty_position_history_archive(self):
        if self.history_manifest is not None:
            return (
                bool(self.history_manifest["complete"])
                and int(self.history_manifest["record_count"]) == 0
                and not self.history
            )
        if self.history:
            return False
        self.history_manifest = {"complete": True, "record_count": 0}
        self.last_error = None
        return True

    def seed_position_history_archive(self, records):
        if self.fail_history_saves:
            self.last_error = "forced Neon position-history seed failure"
            return False
        normalized = [deepcopy(dict(record)) for record in records]
        self.history = {record["position_id"]: record for record in normalized}
        self.history_manifest = {"complete": True, "record_count": len(normalized)}
        self.last_error = None
        return True

    def save_position_history_record(self, record):
        if self.fail_history_saves:
            self.last_error = "forced Neon position-history write failure"
            return False
        if not self.history_manifest or not self.history_manifest["complete"]:
            self.last_error = "archive manifest missing"
            return False
        normalized = deepcopy(dict(record))
        position_id = normalized["position_id"]
        if position_id not in self.history:
            self.history_manifest["record_count"] += 1
        self.history[position_id] = normalized
        self.last_error = None
        return True


def build_runtime(
    path: Path,
    paper_state_store=None,
    *,
    initial_cash: float = 1000.0,
) -> ShadowTradeManagerRuntime:
    runtime = ShadowTradeManagerRuntime(
        initial_cash=initial_cash,
        fee_rate=0.001,
        persistence_dir=str(path),
        paper_state_store=paper_state_store,
    )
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



def test_neon_runtime_snapshot_restores_positions_and_paper_assets_to_new_instance(tmp_path: Path):
    store = _MemoryPaperStateStore()
    runtime1 = build_runtime(tmp_path / "service-one", paper_state_store=store)
    position = runtime1.open_position("BTCUSDT", 100.0, 96.0)

    assert position is not None
    assert store.payload is not None
    saved_positions = store.payload["position_state"]["positions"]
    assert any(row["position_id"] == position.position_id for row in saved_positions)
    assert store.payload["paper_account_state"]["assets"]["BTCUSDT"] == pytest.approx(
        position.quantity
    )

    runtime2 = build_runtime(tmp_path / "service-two", paper_state_store=store)
    restored = runtime2.repository.get(position.position_id)

    assert restored is not None
    assert restored.status is PositionStatus.OPEN
    assert runtime2.execution_adapter.balance.assets["BTCUSDT"] == pytest.approx(
        restored.quantity
    )
    assert runtime2.last_paper_state_reconciliation["durable_state_backend"] == (
        "NEON_POSTGRES"
    )
    assert runtime2.last_paper_state_reconciliation["ready_for_entry"] is True

    runtime2.execution_adapter.market_prices["BTCUSDT"] = 110.0
    closed = runtime2.facade.close_position(restored.position_id, 110.0)

    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    persisted = store.load()
    assert persisted["paper_account_state"]["assets"]["BTCUSDT"] == pytest.approx(0.0)
    restored_closed = next(
        row for row in persisted["position_state"]["positions"]
        if row["position_id"] == position.position_id
    )
    assert restored_closed["status"]["__enum__"] == "PositionStatus:CLOSED"


def test_neon_write_failure_blocks_new_paper_entries(tmp_path: Path):
    store = _MemoryPaperStateStore()
    store.fail_saves = True
    runtime = build_runtime(tmp_path, paper_state_store=store)

    assert runtime.last_paper_state_reconciliation["ready_for_entry"] is False
    orders_before = len(runtime.execution_adapter.orders)

    result = runtime.open_position("BTCUSDT", 100.0, 96.0)

    assert result is None
    assert len(runtime.execution_adapter.orders) == orders_before
    trace = runtime.last_entry_diagnostics["BTCUSDT"]
    assert trace["result"] == "REJECTED_PAPER_STATE_DURABILITY"
    assert trace["risk_reason"] == "PAPER_STATE_DURABILITY_UNAVAILABLE"



def test_neon_restore_rebuilds_realized_loss_periods_before_new_entries(tmp_path: Path):
    store = _MemoryPaperStateStore()
    runtime1 = build_runtime(tmp_path / "first-instance", paper_state_store=store)
    position = runtime1.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None

    closed = runtime1.facade.close_position(position.position_id, 90.0)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert closed.realized_pnl < 0.0
    assert store.payload is not None

    runtime2 = build_runtime(tmp_path / "second-instance", paper_state_store=store)
    restored_loss = runtime2.loss_tracker.snapshot()

    assert restored_loss.daily_pnl == pytest.approx(closed.realized_pnl)
    assert restored_loss.weekly_pnl == pytest.approx(closed.realized_pnl)
    assert restored_loss.monthly_pnl == pytest.approx(closed.realized_pnl)
    assert runtime2.last_paper_state_reconciliation["ready_for_entry"] is True


def test_render_refuses_silent_empty_neon_bootstrap_without_local_state_files(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-paper-state-test")
    monkeypatch.delenv("PAPER_RUNTIME_STATE_ALLOW_EMPTY_BOOTSTRAP", raising=False)
    store = _MemoryPaperStateStore()

    runtime = build_runtime(tmp_path / "fresh-render-instance", paper_state_store=store)

    assert runtime._paper_state_store_required is True
    assert runtime._paper_state_persistence_ready is False
    assert "LOCAL_PAPER_FILES_ABSENT" in (
        runtime._paper_state_persistence_error or ""
    )
    assert store.payload is None

    orders_before = len(runtime.execution_adapter.orders)
    result = runtime.open_position("BTCUSDT", 100.0, 96.0)

    assert result is None
    assert len(runtime.execution_adapter.orders) == orders_before
    trace = runtime.last_entry_diagnostics["BTCUSDT"]
    assert trace["result"] == "REJECTED_PAPER_STATE_DURABILITY"
    assert trace["risk_reason"] == "PAPER_STATE_DURABILITY_UNAVAILABLE"



def test_render_empty_account_bootstrap_requires_exact_service_state_key(
    tmp_path: Path,
    monkeypatch,
):
    service_id = "srv-main-bootstrap-test"
    monkeypatch.setenv("RENDER_SERVICE_ID", service_id)
    monkeypatch.setenv("PAPER_RUNTIME_STATE_ALLOW_EMPTY_BOOTSTRAP", "1")
    monkeypatch.setenv("PAPER_RUNTIME_STATE_ALLOW_EMPTY_BOOTSTRAP_KEY", "srv-other-service")
    store = _MemoryPaperStateStore()
    store.state_key = service_id

    runtime = build_runtime(tmp_path / "fresh-render-instance", paper_state_store=store)

    assert runtime._paper_state_store_required is True
    assert runtime._paper_state_persistence_ready is False
    assert "LOCAL_PAPER_FILES_ABSENT" in (
        runtime._paper_state_persistence_error or ""
    )
    assert store.payload is None


def test_neon_runtime_restores_full_position_history_on_new_instance(tmp_path: Path):
    store = _MemoryPaperStateStore()
    runtime1 = build_runtime(tmp_path / "first-instance", paper_state_store=store)
    position = runtime1.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None

    closed = runtime1.facade.close_position(position.position_id, 110.0)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert position.position_id in store.history

    runtime2 = build_runtime(tmp_path / "second-instance", paper_state_store=store)
    restored_records = runtime2.facade.history_service.repository.get_all_records()
    assert len(restored_records) == 1
    assert restored_records[0].position_id == position.position_id
    assert restored_records[0].realized_pnl == pytest.approx(closed.realized_pnl)
    assert runtime2.facade.history_service.get_all_closed_positions()[0].position_id == (
        position.position_id
    )
    restored_metrics = runtime2.facade.metrics.get_metrics()
    assert restored_metrics.total_positions == 1
    assert restored_metrics.net_pnl == pytest.approx(closed.realized_pnl)
    assert runtime2.last_paper_state_reconciliation["position_history_archive_ready"] is True
    assert runtime2.last_paper_state_reconciliation["position_history_record_count"] == 1
    assert runtime2.last_paper_state_reconciliation["ready_for_entry"] is True


def test_render_blocks_when_durable_position_history_and_local_archive_are_absent(
    tmp_path: Path,
    monkeypatch,
):
    store = _MemoryPaperStateStore()
    first = build_runtime(tmp_path / "first-instance", paper_state_store=store)
    position = first.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None
    assert store.payload is not None
    assert store.history == {}
    # The account snapshot predates the history archive bootstrap: an empty
    # local file and no complete DB manifest must be treated as unknown.
    store.history_manifest = {"complete": False, "record_count": 0}

    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-paper-history-test")
    second = build_runtime(tmp_path / "fresh-render-instance", paper_state_store=store)

    assert second._paper_state_bootstrap_complete is True
    assert second._paper_history_persistence_ready is False
    assert "DURABLE_POSITION_HISTORY_ARCHIVE_INCOMPLETE_OR_ABSENT" in (
        second._paper_history_persistence_error or ""
    )
    assert second.last_paper_state_reconciliation["ready_for_entry"] is False
    orders_before = len(second.execution_adapter.orders)
    assert second.open_position("ETHUSDT", 100.0, 96.0, trade_mode="SCALP") is None
    assert len(second.execution_adapter.orders) == orders_before


def test_render_restart_backfills_recent_closed_position_missing_from_history_table(
    tmp_path: Path,
    monkeypatch,
):
    store = _MemoryPaperStateStore()
    first = build_runtime(
        tmp_path / "first-instance",
        paper_state_store=store,
        initial_cash=5000.0,
    )
    first.update_market("ETHUSDT", price=100.0, **MARKET)

    btc = first.open_position("BTCUSDT", 100.0, 96.0)
    assert btc is not None
    closed_btc = first.facade.close_position(btc.position_id, 110.0)
    assert closed_btc is not None

    # Close the first position before opening the second; the recovery scenario
    # needs two archived trades, not two simultaneous risk slots.
    eth = first.open_position("ETHUSDT", 100.0, 96.0)
    assert eth is not None
    closed_eth = first.facade.close_position(eth.position_id, 110.0)
    assert closed_eth is not None
    assert len(store.history) == 2

    # Simulate the narrow crash window: the 40-day combined position snapshot
    # committed, but the second independent archive insert did not survive.
    store.history.pop(eth.position_id)
    # The archive remains complete through the last committed insert; the
    # closed ETH position is the intervening write that startup must backfill.
    store.history_manifest = {"complete": True, "record_count": len(store.history)}
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-paper-history-backfill")

    restored = build_runtime(tmp_path / "fresh-render-instance", paper_state_store=store)

    assert restored._paper_history_persistence_ready is True
    assert set(store.history) == {btc.position_id, eth.position_id}
    assert restored.facade.metrics.get_metrics().total_positions == 2
    assert restored.last_paper_state_reconciliation["ready_for_entry"] is True


def test_position_history_database_write_failure_blocks_following_entries(tmp_path: Path):
    store = _MemoryPaperStateStore()
    runtime = build_runtime(tmp_path, paper_state_store=store)
    position = runtime.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None

    store.fail_history_saves = True
    with pytest.raises(RuntimeError, match="DURABLE_POSITION_HISTORY_WRITE_FAILED"):
        runtime.facade.close_position(position.position_id, 110.0)

    assert runtime._paper_history_persistence_ready is False
    assert runtime.last_paper_state_reconciliation["ready_for_entry"] is False
    orders_before = len(runtime.execution_adapter.orders)
    assert runtime.open_position("ETHUSDT", 100.0, 96.0, trade_mode="SCALP") is None
    assert len(runtime.execution_adapter.orders) == orders_before


def test_neon_snapshot_skips_last_price_only_updates_and_throttles_high_water_writes(tmp_path: Path):
    store = _MemoryPaperStateStore()
    runtime = build_runtime(tmp_path, paper_state_store=store)
    position = runtime.open_position("BTCUSDT", 100.0, 96.0)
    assert position is not None

    baseline_writes = store.save_count
    current = runtime.repository.get(position.position_id)
    current.current_price = 100.5
    runtime.repository.update(current)
    assert store.save_count == baseline_writes

    current = runtime.repository.get(position.position_id)
    current.highest_price = 101.0
    current.max_profit_percent = 1.0
    runtime.repository.update(current)
    assert store.save_count == baseline_writes

    # A risk-control change is not transient: persist it immediately.
    current = runtime.repository.get(position.position_id)
    current.stop_loss = 99.0
    runtime.repository.update(current)
    assert store.save_count == baseline_writes + 1

    # The next high-water update becomes durable once the bounded interval elapses.
    runtime._paper_state_last_save_at -= 31.0
    current = runtime.repository.get(position.position_id)
    current.highest_price = 102.0
    current.max_profit_percent = 2.0
    runtime.repository.update(current)
    assert store.save_count == baseline_writes + 2
    assert store.payload["position_state"]["positions"][0]["highest_price"] == pytest.approx(102.0)

def test_neon_restore_refuses_to_overwrite_newer_local_state_after_failed_persist(
    tmp_path: Path,
):
    store = _MemoryPaperStateStore()
    first = build_runtime(tmp_path, paper_state_store=store)
    position = first.open_position("BTCUSDT", 100.0, 96.0)

    assert position is not None
    durable_before_exit = deepcopy(store.payload)
    assert durable_before_exit is not None

    # The Paper execution and local JSON writes succeed, but the matching Neon
    # state-row update fails. The old durable row must not overwrite the newer
    # local account/position state on the next process start.
    store.fail_saves = True
    closed = first.facade.close_position(position.position_id, 110.0)

    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert store.payload == durable_before_exit

    local_account = json.loads(
        (tmp_path / "paper_account.json").read_text(encoding="utf-8")
    )
    assert local_account["assets"]["BTCUSDT"] == pytest.approx(0.0)

    second = build_runtime(tmp_path, paper_state_store=store)
    restored_local = second.repository.get(position.position_id)

    assert restored_local is not None
    assert restored_local.status is PositionStatus.CLOSED
    assert second.execution_adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(0.0)
    assert second.last_paper_state_reconciliation["ready_for_entry"] is False
    assert "LOCAL_POSITION_STATE_CONFLICT_WITH_NEON" in (
        second.last_paper_state_reconciliation["durable_state_error"] or ""
    )
    assert store.payload == durable_before_exit

def test_local_position_snapshot_rejects_duplicate_ids_instead_of_overwriting(
    tmp_path: Path,
):
    from trade_manager.repository import PositionRepository
    from trade_manager.models import Position, PositionSide

    source = PositionRepository()
    position = Position(
        position_id="POS-DUPLICATE",
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        status=PositionStatus.OPEN,
        quantity=0.5,
        entry_price=100.0,
        current_price=100.0,
        stop_loss=96.0,
        take_profit=None,
    )
    source.add(position)
    snapshot = source.export_snapshot()
    snapshot["positions"].append(deepcopy(snapshot["positions"][0]))

    path = tmp_path / "positions.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")

    with pytest.raises(RuntimeError, match="duplicate position id"):
        PositionRepository(persistence_path=str(path))

