from dataclasses import asdict

import pytest

from trade_manager.history import PositionHistoryRecord, PositionHistoryRepository


def _record():
    return PositionHistoryRecord(
        position_id="pos-persist-1", symbol="BTCUSDT", side="LONG", quantity=1.0,
        entry_price=100.0, exit_price=101.0, stop_loss=98.0, take_profit=101.0,
        highest_price=101.0, lowest_price=99.0, max_profit_percent=1.0,
        max_drawdown_percent=-1.0, opened_at=1000.0, closed_at=1600.0,
        close_reason="TAKE_PROFIT", gross_pnl=1.0, realized_pnl=0.799,
        total_fees=0.201, entry_fee=0.1, exit_fee=0.101, holding_hours=1/6,
        roi_percent=0.799, entry_metadata={"score": 72, "mtf": {"5m": "bullish"}},
        exit_metadata={"exit_price": 101.0}, metadata={"multi_candle": {"5": "bullish"}},
    )


def test_position_history_survives_repository_reload(tmp_path):
    path = tmp_path / "position_history.json"
    first = PositionHistoryRepository(str(path))
    first.add_record(_record())
    second = PositionHistoryRepository(str(path))
    records = second.get_all_records()
    assert len(records) == 1
    record = records[0]
    assert record.position_id == "pos-persist-1"
    assert record.realized_pnl == 0.799
    assert record.entry_metadata["score"] == 72
    assert record.metadata["multi_candle"]["5"] == "bullish"


def test_position_history_upsert_does_not_duplicate_ids(tmp_path):
    path = tmp_path / "position_history.json"
    repo = PositionHistoryRepository(str(path))
    record = _record()
    repo.add_record(record)
    record.realized_pnl = 0.5
    repo.add_record(record)
    records = repo.get_all_records()
    assert len(records) == 1
    assert records[0].realized_pnl == 0.5

def test_empty_local_position_history_cannot_certify_incomplete_durable_archive(tmp_path):
    path = tmp_path / "position_history.json"
    path.write_text("[]", encoding="utf-8")
    repo = PositionHistoryRepository(str(path))
    durable_record = asdict(_record())

    class IncompleteStore:
        last_error = None

        def __init__(self):
            self.seed_called = False

        def load_position_history_state(self):
            return {
                "manifest_exists": True,
                "complete": False,
                "expected_record_count": 1,
                "actual_record_count": 1,
                "records": [durable_record],
            }

        def seed_position_history_archive(self, records):
            self.seed_called = True
            return True

        def save_position_history_record(self, record):
            return True

    store = IncompleteStore()

    with pytest.raises(
        RuntimeError,
        match="DURABLE_POSITION_HISTORY_ARCHIVE_INCOMPLETE_OR_ABSENT",
    ):
        repo.attach_durable_store(store, allow_empty_bootstrap=False)

    assert store.seed_called is False
    assert repo.get_all_records() == []

def test_explicit_empty_bootstrap_initializes_only_a_missing_archive(tmp_path):
    class EmptyStore:
        last_error = None

        def __init__(self):
            self.state = {
                "manifest_exists": False,
                "complete": False,
                "expected_record_count": 0,
                "actual_record_count": 0,
                "records": [],
            }
            self.initializer_calls = 0
            self.seed_calls = 0

        def load_position_history_state(self):
            return dict(self.state)

        def initialize_empty_position_history_archive(self):
            self.initializer_calls += 1
            self.state.update({
                "manifest_exists": True,
                "complete": True,
                "expected_record_count": 0,
                "actual_record_count": 0,
            })
            return True

        def seed_position_history_archive(self, records):
            self.seed_calls += 1
            return True

        def save_position_history_record(self, record):
            return True

    store = EmptyStore()
    repository = PositionHistoryRepository(str(tmp_path / "absent-history.json"))

    repository.attach_durable_store(store, allow_empty_bootstrap=True)

    assert store.initializer_calls == 1
    assert store.seed_calls == 0
    assert repository.get_all_records() == []


def test_explicit_empty_bootstrap_refuses_existing_incomplete_manifest(tmp_path):
    class ExistingIncompleteStore:
        last_error = None

        def __init__(self):
            self.initializer_calls = 0

        def load_position_history_state(self):
            return {
                "manifest_exists": True,
                "complete": False,
                "expected_record_count": 0,
                "actual_record_count": 0,
                "records": [],
            }

        def initialize_empty_position_history_archive(self):
            self.initializer_calls += 1
            return True

        def seed_position_history_archive(self, records):
            raise AssertionError("must not replace an existing archive")

        def save_position_history_record(self, record):
            return True

    store = ExistingIncompleteStore()
    repository = PositionHistoryRepository(str(tmp_path / "absent-history.json"))

    with pytest.raises(
        RuntimeError,
        match="DURABLE_POSITION_HISTORY_ARCHIVE_INCOMPLETE_OR_ABSENT",
    ):
        repository.attach_durable_store(store, allow_empty_bootstrap=True)

    assert store.initializer_calls == 0


def test_explicit_empty_bootstrap_refuses_an_existing_empty_local_file(tmp_path):
    class EmptyStore:
        last_error = None

        def load_position_history_state(self):
            return {
                "manifest_exists": False,
                "complete": False,
                "expected_record_count": 0,
                "actual_record_count": 0,
                "records": [],
            }

        def initialize_empty_position_history_archive(self):
            raise AssertionError("ambiguous local file must block bootstrap")

        def seed_position_history_archive(self, records):
            raise AssertionError("must not replace an archive")

        def save_position_history_record(self, record):
            return True

    path = tmp_path / "existing-empty-history.json"
    path.write_text("[]", encoding="utf-8")
    repository = PositionHistoryRepository(str(path))

    with pytest.raises(
        RuntimeError,
        match="DURABLE_POSITION_HISTORY_ARCHIVE_INCOMPLETE_OR_ABSENT",
    ):
        repository.attach_durable_store(EmptyStore(), allow_empty_bootstrap=True)


@pytest.mark.parametrize(
    "field_path,bad_value",
    [
        (("realized_pnl",), float("nan")),
        (("gross_pnl",), float("inf")),
        (("take_profit",), float("nan")),
        (("metadata", "nested", "value"), float("-inf")),
        (("entry_context", "factor"), float("nan")),
    ],
)
def test_position_history_rejects_non_finite_values_before_persistence(
    tmp_path, field_path, bad_value
):
    path = tmp_path / "position_history.json"
    repository = PositionHistoryRepository(str(path))
    payload = asdict(_record())
    target = payload
    for key in field_path[:-1]:
        target = target.setdefault(key, {})
    target[field_path[-1]] = bad_value

    with pytest.raises(ValueError, match="finite"):
        PositionHistoryRecord(**payload)

    assert repository.get_all_records() == []
    assert not path.exists()


def test_mutated_position_history_record_is_revalidated_before_upsert(tmp_path):
    path = tmp_path / "position_history.json"
    repository = PositionHistoryRepository(str(path))
    record = _record()
    record.realized_pnl = float("nan")

    with pytest.raises(ValueError, match="realized_pnl must be finite"):
        repository.add_record(record)

    assert repository.get_all_records() == []
    assert not path.exists()
