import pytest
from core.account_connection import AccountConnection, ConnectionState, CredentialReference
from core.account_registry import AccountRegistry, AccountRole, RegisteredAccount
from core.execution_models import OrderSide, OrderStatus
from core.paper_execution_adapter import PaperExecutionAdapter
from core.paper_replica_executor import PaperReplicaExecutor
from core.replication_dispatcher import TradeReplicationDispatcher
from core.trade_replication import MasterTradeIntent


def _user(connection_id: str, capital: float):
    from core.execution_profile import AccountScope, ExecutionProfile

    profile = ExecutionProfile(
        profile_id=connection_id,
        exchange="BINANCE",
        account_scope=AccountScope.USER_SPOT,
        account_ref=connection_id,
        live_enabled=False,
    )
    connection = AccountConnection(
        connection_id=connection_id,
        profile=profile,
        credential=CredentialReference(f"vault://binance/{connection_id}"),
        state=ConnectionState.READY,
    )
    return RegisteredAccount(connection, AccountRole.FOLLOWER, capital)


def test_one_master_intent_executes_to_multiple_independent_paper_accounts():
    registry = AccountRegistry()
    registry.register(_user("user-20", 350.0))
    registry.register(_user("user-21", 700.0))
    registry.register(_user("user-22", 2000.0))

    adapters = {
        "user-20": PaperExecutionAdapter(initial_cash=350.0, fee_rate=0.001),
        "user-21": PaperExecutionAdapter(initial_cash=700.0, fee_rate=0.001),
        "user-22": PaperExecutionAdapter(initial_cash=2000.0, fee_rate=0.001),
    }
    executor = PaperReplicaExecutor(adapters)
    dispatcher = TradeReplicationDispatcher(registry)

    intent = MasterTradeIntent.open(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        reference_capital=1000.0,
        target_position_value=50.0,
        reference_entry_price=100.0,
        stop_loss_price=98.0,
        trade_mode="SCALP",
        intent_id="INTENT-E2E-1",
    )

    result = dispatcher.dispatch(intent, executor.execute)

    assert result.planned == 3
    assert result.dispatched == 3
    assert result.failed == 0
    assert [x.target_quote_value for x in result.instructions] == [17.5, 35.0, 100.0]

    assert adapters["user-20"].balance.assets["BTCUSDT"] == 0.175
    assert adapters["user-21"].balance.assets["BTCUSDT"] == 0.35
    assert adapters["user-22"].balance.assets["BTCUSDT"] == 1.0

    # The dispatcher/executor use the price embedded in the shared intent.
    # No adapter market-price lookup is required.
    assert all(
        execution.result.status is OrderStatus.FILLED
        for execution in executor.executions
    )
    assert all(
        execution.result.requested_price == 100.0
        for execution in executor.executions
    )


def test_repeat_of_same_master_intent_does_not_duplicate_paper_orders():
    registry = AccountRegistry()
    registry.register(_user("user-20", 350.0))

    adapter = PaperExecutionAdapter(initial_cash=350.0, fee_rate=0.001)
    executor = PaperReplicaExecutor({"user-20": adapter})
    dispatcher = TradeReplicationDispatcher(registry)

    intent = MasterTradeIntent.open(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        reference_capital=1000.0,
        target_position_value=50.0,
        reference_entry_price=100.0,
        intent_id="INTENT-E2E-2",
    )

    first = dispatcher.dispatch(intent, executor.execute)
    second = dispatcher.dispatch(intent, executor.execute)

    assert first.dispatched == 1
    assert second.dispatched == 0
    assert second.skipped_duplicates == 1
    assert len(adapter.orders) == 1
    assert adapter.balance.assets["BTCUSDT"] == 0.175



def test_same_open_intent_is_idempotent_after_process_restart(tmp_path):
    registry = AccountRegistry()
    registry.register(_user("user-20", 350.0))

    adapter_path = tmp_path / "paper-account.json"
    position_path = tmp_path / "replica-state.json"

    adapter = PaperExecutionAdapter(
        initial_cash=350.0,
        fee_rate=0.001,
        state_path=str(adapter_path),
    )
    first_store = __import__("core.replica_position_state", fromlist=["ReplicaPositionStateStore"]).ReplicaPositionStateStore(
        str(position_path)
    )
    first_executor = PaperReplicaExecutor(
        {"user-20": adapter},
        position_store=first_store,
    )
    dispatcher = TradeReplicationDispatcher(registry)

    intent = MasterTradeIntent.open(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        reference_capital=1000.0,
        target_position_value=50.0,
        reference_entry_price=100.0,
        master_position_id="MASTER-RESTART-1",
        intent_id="INTENT-RESTART-1",
    )

    first = dispatcher.dispatch(intent, first_executor.execute)
    assert first.dispatched == 1
    assert adapter.balance.assets["BTCUSDT"] == 0.175

    restored_adapter = PaperExecutionAdapter(
        initial_cash=350.0,
        fee_rate=0.001,
        state_path=str(adapter_path),
    )
    restored_store = __import__("core.replica_position_state", fromlist=["ReplicaPositionStateStore"]).ReplicaPositionStateStore(
        str(position_path)
    )
    restored_executor = PaperReplicaExecutor(
        {"user-20": restored_adapter},
        position_store=restored_store,
    )

    retry = restored_executor.execute(first.instructions[0])
    assert retry is True
    # Orders are intentionally not restored by PaperExecutionAdapter; the
    # persisted account balance proves the original execution survived restart,
    # while the replica state makes the retry a safe no-op.
    assert len(restored_adapter.orders) == 0
    assert restored_adapter.balance.assets["BTCUSDT"] == 0.175



def test_same_close_intent_is_idempotent_after_process_restart(tmp_path):
    registry = AccountRegistry()
    registry.register(_user("user-20", 350.0))

    adapter_path = tmp_path / "paper-account.json"
    position_path = tmp_path / "replica-state.json"

    adapter = PaperExecutionAdapter(
        initial_cash=350.0,
        fee_rate=0.001,
        state_path=str(adapter_path),
    )
    store = __import__("core.replica_position_state", fromlist=["ReplicaPositionStateStore"]).ReplicaPositionStateStore(
        str(position_path)
    )
    executor = PaperReplicaExecutor({"user-20": adapter}, position_store=store)
    dispatcher = TradeReplicationDispatcher(registry)

    open_intent = MasterTradeIntent.open(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        reference_capital=1000.0,
        target_position_value=50.0,
        reference_entry_price=100.0,
        master_position_id="MASTER-CLOSE-RESTART",
        intent_id="INTENT-CLOSE-RESTART-OPEN",
    )
    assert dispatcher.dispatch(open_intent, executor.execute).dispatched == 1

    close_intent = MasterTradeIntent.close(
        symbol="BTCUSDT",
        side=OrderSide.SELL,
        reference_close_price=105.0,
        master_position_id="MASTER-CLOSE-RESTART",
        close_fraction=1.0,
        intent_id="INTENT-CLOSE-RESTART",
    )
    first_close = dispatcher.dispatch(close_intent, executor.execute)
    assert first_close.dispatched == 1

    restored_adapter = PaperExecutionAdapter(
        initial_cash=350.0,
        fee_rate=0.001,
        state_path=str(adapter_path),
    )
    restored_store = __import__("core.replica_position_state", fromlist=["ReplicaPositionStateStore"]).ReplicaPositionStateStore(
        str(position_path)
    )
    restored_executor = PaperReplicaExecutor(
        {"user-20": restored_adapter},
        position_store=restored_store,
    )

    retry = restored_executor.execute(first_close.instructions[0])
    assert retry is True
    assert restored_adapter.balance.assets.get("BTCUSDT", 0.0) == 0.0


def _replica_instruction(action="OPEN", *, reference_close_price=105.0):
    from core.execution_models import OrderSide
    from core.trade_replication import (
        FollowerAccount,
        MasterTradeIntent,
        TradeReplicationPlanner,
    )

    if action == "OPEN":
        intent = MasterTradeIntent.open(
            symbol="BTCUSDT",
            side=OrderSide.BUY,
            reference_capital=1000.0,
            target_position_value=50.0,
            reference_entry_price=100.0,
            stop_loss_price=98.0,
            master_position_id="MASTER-RECEIPT-1",
            intent_id="INTENT-RECEIPT-OPEN",
        )
    else:
        intent = MasterTradeIntent.close(
            symbol="BTCUSDT",
            side=OrderSide.SELL,
            reference_close_price=reference_close_price,
            master_position_id="MASTER-RECEIPT-1",
            close_fraction=1.0,
            intent_id="INTENT-RECEIPT-CLOSE",
        )
    return TradeReplicationPlanner.plan(
        intent, [FollowerAccount("user-20", 350.0)]
    )[0]


def test_open_fill_receipt_prevents_duplicate_after_replica_store_write_failure_and_restart(tmp_path):
    from core.replica_position_state import ReplicaPositionStateStore

    adapter_path = tmp_path / "paper-account.json"
    replica_path = tmp_path / "replica-state.json"
    adapter = PaperExecutionAdapter(
        initial_cash=350.0, fee_rate=0.001, state_path=str(adapter_path)
    )
    instruction = _replica_instruction("OPEN")

    class FailingRegisterStore(ReplicaPositionStateStore):
        def register(self, position):
            raise OSError("replica state write failed after Paper fill")

    failing_store = FailingRegisterStore(str(replica_path))
    first_executor = PaperReplicaExecutor(
        {"user-20": adapter}, position_store=failing_store
    )
    with pytest.raises(OSError, match="replica state write failed"):
        first_executor.execute(instruction)

    cash_after_first_fill = adapter.balance.cash
    quantity_after_first_fill = adapter.balance.assets["BTCUSDT"]
    assert quantity_after_first_fill == pytest.approx(0.175)
    assert len(adapter._replication_execution_receipts) == 1

    restored_adapter = PaperExecutionAdapter(
        initial_cash=350.0, fee_rate=0.001, state_path=str(adapter_path)
    )
    restored_store = ReplicaPositionStateStore(str(replica_path))
    restored_executor = PaperReplicaExecutor(
        {"user-20": restored_adapter}, position_store=restored_store
    )

    assert restored_executor.execute(instruction) is True
    assert restored_adapter.balance.cash == pytest.approx(cash_after_first_fill)
    assert restored_adapter.balance.assets["BTCUSDT"] == pytest.approx(
        quantity_after_first_fill
    )
    assert len(restored_adapter.orders) == 1
    recovered = restored_store.by_master_position("MASTER-RECEIPT-1", "user-20")
    assert len(recovered) == 1
    assert recovered[0].quantity == pytest.approx(0.175)


def test_close_fill_receipt_prevents_duplicate_after_replica_close_write_failure_and_restart(tmp_path):
    from core.replica_position_state import ReplicaPositionStateStore

    adapter_path = tmp_path / "paper-account.json"
    replica_path = tmp_path / "replica-state.json"
    adapter = PaperExecutionAdapter(
        initial_cash=350.0, fee_rate=0.001, state_path=str(adapter_path)
    )
    store = ReplicaPositionStateStore(str(replica_path))
    executor = PaperReplicaExecutor({"user-20": adapter}, position_store=store)
    open_instruction = _replica_instruction("OPEN")
    assert executor.execute(open_instruction) is True

    close_instruction = _replica_instruction("CLOSE")

    def fail_close_persistence(**kwargs):
        raise OSError("replica close state write failed after Paper fill")

    store.apply_close = fail_close_persistence
    with pytest.raises(OSError, match="replica close state write failed"):
        executor.execute(close_instruction)

    cash_after_first_close = adapter.balance.cash
    assert adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(0.0)
    assert len(adapter._replication_execution_receipts) == 2

    restored_adapter = PaperExecutionAdapter(
        initial_cash=350.0, fee_rate=0.001, state_path=str(adapter_path)
    )
    restored_store = ReplicaPositionStateStore(str(replica_path))
    restored_executor = PaperReplicaExecutor(
        {"user-20": restored_adapter}, position_store=restored_store
    )

    assert restored_executor.execute(close_instruction) is True
    assert restored_adapter.balance.cash == pytest.approx(cash_after_first_close)
    assert restored_adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(0.0)
    position = restored_store.by_master_position(
        "MASTER-RECEIPT-1", "user-20"
    )[0]
    assert position.is_active is False


def test_replication_receipt_rejects_reused_client_order_id_with_changed_parameters():
    from dataclasses import replace
    from core.execution_models import ExecutionContext, ExecutionRequest, OrderSide, OrderType, ExecutionSource

    adapter = PaperExecutionAdapter(initial_cash=350.0, fee_rate=0.001)
    instruction = _replica_instruction("OPEN")
    executor = PaperReplicaExecutor({"user-20": adapter})
    assert executor.execute(instruction) is True

    changed = replace(instruction, reference_entry_price=101.0)
    request = ExecutionRequest(
        symbol=changed.symbol,
        side=changed.side,
        order_type=OrderType.MARKET,
        price=changed.reference_entry_price,
        stop_price=changed.stop_loss_price,
        quantity=changed.target_quote_value / changed.reference_entry_price,
        client_order_id=(
            f"REPL-{changed.intent_id[:12]}-{changed.connection_id[:12]}"
        ),
        context=ExecutionContext(
            exchange_name=adapter.exchange_name,
            source=ExecutionSource.PAPER,
            metadata={
                "replication_connection_id": changed.connection_id,
                "replication_intent_id": changed.intent_id,
                "replication_action": changed.action.value,
                "master_position_id": changed.master_position_id,
            },
        ),
    )
    with pytest.raises(ValueError, match="reused with different order parameters"):
        adapter.execute(request)
    assert adapter.balance.assets["BTCUSDT"] == pytest.approx(0.175)

