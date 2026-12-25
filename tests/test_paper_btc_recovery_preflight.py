from copy import deepcopy

from core.paper_btc_recovery_preflight import (
    BLOCKED_DUPLICATE_SEQUENCE, BLOCKED_HISTORY_INTEGRITY,
    BLOCKED_INVALID_SEQUENCE, READY_FOR_INDEX, READ_ERROR,
    analyze_btc_recovery_sequence_preflight,
)
from core.paper_btc_recovery_events import EVIDENCE_TYPE, build_btc_recovery_event


class Store:
    def __init__(self, rows=None, error=None):
        self.rows = deepcopy(rows or [])
        self.last_error = error
        self.read_calls = 0
        self.evidence_type = EVIDENCE_TYPE
    def read_all_readonly(self):
        self.read_calls += 1
        return deepcopy(self.rows)


def event(seq, position="p", at=None):
    record = build_btc_recovery_event(
        position_id=position, event_type="ELIGIBILITY_CONFIRMED",
        event_at=at or 1_800_000_000_000 + seq,
        context={"eligible": True, "pnl_percent": -1, "swing_score": 80,
                 "rsi5m": 40, "btc_crashing": False, "swing_signal": "BUY",
                 "mtf_aligned_bullish": True, "ema100_trend": True},
    )
    record["event_sequence"] = seq
    return record


def test_clean_history_is_ready_and_read_only():
    store = Store([event(1, "p1"), event(2, "p2")])
    before = deepcopy(store.rows)
    result = analyze_btc_recovery_sequence_preflight(store)
    assert result["status"] == READY_FOR_INDEX
    assert result["sequence_gaps"] == []
    assert store.rows == before and store.read_calls == 1


def test_duplicate_sequence_blocks_index():
    result = analyze_btc_recovery_sequence_preflight(
        Store([event(1, "p1"), event(1, "p2")]))
    assert result["status"] == BLOCKED_DUPLICATE_SEQUENCE
    assert result["duplicate_sequences"] == [{"sequence": 1, "count": 2}]


def test_gap_blocks_index_and_is_reported():
    result = analyze_btc_recovery_sequence_preflight(
        Store([event(1, "p1"), event(3, "p2")]))
    assert result["status"] == BLOCKED_HISTORY_INTEGRITY
    assert result["sequence_gaps"] == [2]
    assert result["sequence_gap_count"] == 1
    assert result["sequence_gaps_truncated"] is False


def test_missing_and_non_integer_sequences_block_index():
    missing = event(1)
    del missing["event_sequence"]
    invalid = event(2, "p2")
    invalid["event_sequence"] = True
    result = analyze_btc_recovery_sequence_preflight(Store([missing, invalid]))
    assert result["status"] == BLOCKED_INVALID_SEQUENCE
    assert result["missing_sequences"] == 1
    assert result["invalid_sequence_rows"] == 2


def test_duplicate_event_ids_and_capture_ids_block_index():
    first, second = event(1), event(2, "p2")
    second["event_id"] = first["event_id"]
    second["capture_id"] = first["capture_id"]
    result = analyze_btc_recovery_sequence_preflight(Store([first, second]))
    assert result["status"] == BLOCKED_HISTORY_INTEGRITY
    assert result["duplicate_event_ids"] == result["duplicate_capture_ids"] == 1


def test_read_error_fails_closed():
    result = analyze_btc_recovery_sequence_preflight(Store(error="offline"))
    assert result["status"] == READ_ERROR
    assert result["row_count"] == 0


def test_preflight_rejects_store_without_explicit_read_only_contract():
    class UnsafeStore:
        evidence_type = EVIDENCE_TYPE
        def read_all(self):
            raise AssertionError("generic read_all must never be called")

    result = analyze_btc_recovery_sequence_preflight(UnsafeStore())
    assert result["status"] == READ_ERROR
    assert "read-only" in result["history_errors"][0]


def test_records_analyzer_is_pure_and_accepts_clean_event_rows():
    from core.paper_btc_recovery_preflight import (
        READY_FOR_INDEX,
        analyze_btc_recovery_sequence_records,
    )
    rows = [event(1, "p1"), event(2, "p2")]
    before = deepcopy(rows)
    result = analyze_btc_recovery_sequence_records(rows)
    assert result["status"] == READY_FOR_INDEX
    assert rows == before



def test_missing_history_result_is_not_misclassified_as_empty_clean_history():
    from core.paper_btc_recovery_preflight import (
        analyze_btc_recovery_sequence_records,
    )

    class MissingResultStore:
        evidence_type = EVIDENCE_TYPE
        last_error = None

        def read_all_readonly(self):
            return None

    direct = analyze_btc_recovery_sequence_records(None)
    via_store = analyze_btc_recovery_sequence_preflight(MissingResultStore())

    assert direct["status"] == BLOCKED_HISTORY_INTEGRITY
    assert "missing result" in direct["history_errors"][0]
    assert via_store["status"] == BLOCKED_HISTORY_INTEGRITY
    assert via_store["row_count"] == 0
