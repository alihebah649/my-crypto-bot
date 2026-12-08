import pytest

from core.replication_delivery import (
    DeliveryState,
    ReplicationDeliveryLedger,
)


def test_same_intent_and_account_returns_same_delivery_record():
    ledger = ReplicationDeliveryLedger()

    first = ledger.register_new(
        intent_id="INTENT-1",
        connection_id="user-20",
        action="OPEN",
    )
    second = ledger.register_new(
        intent_id="INTENT-1",
        connection_id="user-20",
        action="OPEN",
    )

    assert first == second
    assert ledger.all() == (first,)


def test_different_accounts_get_independent_delivery_keys():
    ledger = ReplicationDeliveryLedger()

    user_20 = ledger.register_new(
        intent_id="INTENT-1",
        connection_id="user-20",
        action="OPEN",
    )
    user_21 = ledger.register_new(
        intent_id="INTENT-1",
        connection_id="user-21",
        action="OPEN",
    )

    assert user_20.delivery_key != user_21.delivery_key
    assert len(ledger.all()) == 2


def test_delivery_state_can_be_retried_without_changing_identity():
    ledger = ReplicationDeliveryLedger()
    record = ledger.register_new(
        intent_id="INTENT-1",
        connection_id="user-20",
        action="OPEN",
    )

    dispatched = ledger.transition(record.delivery_key, DeliveryState.DISPATCHED)
    failed = ledger.transition(record.delivery_key, DeliveryState.FAILED)

    assert dispatched.delivery_key == record.delivery_key
    assert failed.delivery_key == record.delivery_key
    assert failed.intent_id == "INTENT-1"
    assert failed.connection_id == "user-20"


def test_delivery_key_validation():
    with pytest.raises(ValueError):
        ReplicationDeliveryLedger.make_key(
            intent_id="",
            connection_id="user-20",
            action="OPEN",
        )

    with pytest.raises(ValueError):
        ReplicationDeliveryLedger.make_key(
            intent_id="INTENT-1",
            connection_id="",
            action="OPEN",
        )

    with pytest.raises(ValueError):
        ReplicationDeliveryLedger.make_key(
            intent_id="INTENT-1",
            connection_id="user-20",
            action="",
        )

def test_delivery_claim_is_atomic_for_concurrent_workers():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ledger = ReplicationDeliveryLedger()
    barrier = Barrier(2)

    def claim(_):
        barrier.wait(timeout=2)
        return ledger.claim_for_dispatch(
            intent_id="INTENT-CONCURRENT",
            connection_id="user-20",
            action="OPEN",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, (1, 2)))

    assert sum(1 for _, claimed in results if claimed) == 1
    assert sum(1 for _, claimed in results if not claimed) == 1
    assert ledger.all()[0].state is DeliveryState.DISPATCHED


def test_failed_delivery_can_be_claimed_again_atomically():
    ledger = ReplicationDeliveryLedger()
    record, claimed = ledger.claim_for_dispatch(
        intent_id="INTENT-RETRY",
        connection_id="user-20",
        action="OPEN",
    )
    assert claimed is True
    failed = ledger.transition(record.delivery_key, DeliveryState.FAILED)

    retry, claimed_again = ledger.claim_for_dispatch(
        intent_id="INTENT-RETRY",
        connection_id="user-20",
        action="OPEN",
    )
    assert claimed_again is True
    assert retry.delivery_key == failed.delivery_key
    assert retry.state is DeliveryState.DISPATCHED

