from __future__ import annotations

import base64
import gzip
import json

import pytest

from scripts.neon_paper_lab_state_preflight import (
    analyze_paper_lab_state_records,
    run_preflight,
)


def _record(venue="BYBIT", *, compressed=True, positions=None, cash=875.0):
    account = {
        "version": 1,
        "cash": cash,
        "reserved": 0.0,
        "assets": {"BTCUSDT": 0.01},
        "market_prices": {},
        "fee_rate": 0.001,
    }
    position_state = {
        "version": 1,
        "positions": positions if positions is not None else [
            {"position_id": "open-1", "symbol": "BTCUSDT", "status": "OPEN"},
            {"position_id": "closed-1", "symbol": "ETHUSDT", "status": "CLOSED"},
        ],
    }
    row = {
        "record_id": "paper_venue_lab_runtime_v1",
        "schema_version": 1,
        "venue": venue,
    }
    if compressed:
        payload = json.dumps(
            {"account": account, "positions": position_state},
            separators=(",", ":"),
        ).encode()
        row["state_compression"] = "gzip+base64+json"
        row["state_payload"] = base64.b64encode(
            gzip.compress(payload, mtime=0)
        ).decode("ascii")
    else:
        row.update({"account": account, "positions": position_state})
    return row


def test_valid_compressed_lab_snapshot_passes_without_exposing_balances():
    report = analyze_paper_lab_state_records([_record()], "BYBIT")
    assert report["status"] == "PASS"
    assert report["venue"] == "BYBIT"
    assert report["active_positions"] == 1
    assert report["closed_positions_in_snapshot"] == 1
    assert report["asset_count"] == 1
    assert "cash" not in report
    assert report["read_only"] is True


def test_legacy_uncompressed_okx_lab_snapshot_remains_readable():
    report = analyze_paper_lab_state_records(
        [_record("OKX", compressed=False)], "OKX"
    )
    assert report["status"] == "PASS"
    assert report["snapshot_compression"] == "legacy-uncompressed"


@pytest.mark.parametrize(
    ("records", "venue", "reason"),
    [
        ([], "BYBIT", "PAPER_LAB_STATE_SNAPSHOT_MISSING"),
        ([_record("BYBIT"), _record("BYBIT")], "BYBIT",
         "PAPER_LAB_STATE_RECORD_COUNT_INVALID"),
        ([_record("BYBIT")], "OKX", "PAPER_LAB_STATE_VENUE_MISMATCH"),
        ([{**_record(), "record_id": "wrong"}], "BYBIT",
         "PAPER_LAB_STATE_RECORD_ID_MISMATCH"),
        ([_record("BYBIT") | {"schema_version": 99}], "BYBIT",
         "PAPER_LAB_STATE_SCHEMA_UNSUPPORTED"),
    ],
)
def test_invalid_or_missing_lab_snapshot_fails_closed(records, venue, reason):
    report = analyze_paper_lab_state_records(records, venue)
    assert report["status"] == "BLOCKED"
    assert report["reason"] == reason


def test_boolean_schema_version_is_rejected_as_corrupt():
    row = _record("BYBIT")
    row["schema_version"] = True
    report = analyze_paper_lab_state_records([row], "BYBIT")
    assert report["status"] == "BLOCKED"
    assert report["reason"] == "PAPER_LAB_STATE_SCHEMA_UNSUPPORTED"


def test_corrupt_compressed_payload_is_blocked_without_leaking_payload():
    row = _record()
    row["state_payload"] = base64.b64encode(b"not-gzip").decode("ascii")
    report = analyze_paper_lab_state_records([row], "BYBIT")
    assert report["status"] == "BLOCKED"
    assert report["reason"] == "PAPER_LAB_STATE_SNAPSHOT_INVALID"
    assert report["error_type"] == "ValueError"
    assert "not-gzip" not in json.dumps(report)


def test_duplicate_position_identity_is_blocked():
    duplicate = [
        {"position_id": "same", "status": "OPEN"},
        {"position_id": "same", "status": "CLOSED"},
    ]
    report = analyze_paper_lab_state_records(
        [_record("OKX", positions=duplicate)], "OKX"
    )
    assert report["status"] == "BLOCKED"
    assert report["reason"] == "PAPER_LAB_STATE_SNAPSHOT_INVALID"


def test_non_finite_account_values_are_blocked():
    report = analyze_paper_lab_state_records(
        [_record("BYBIT", cash=float("nan"))], "BYBIT"
    )
    assert report["status"] == "BLOCKED"
    assert report["reason"] == "PAPER_LAB_STATE_SNAPSHOT_INVALID"


def test_read_preflight_requires_explicit_evidence_dsn_and_never_falls_back(
    monkeypatch,
):
    monkeypatch.delenv("PAPER_EVIDENCE_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgres://must-not-be-used")
    code, report = run_preflight(venue="BYBIT")
    assert code == 3
    assert report["reason"] == "PAPER_EVIDENCE_DATABASE_URL_NOT_CONFIGURED"


class _FakeStore:
    def __init__(self, records, error=None):
        self.records = records
        self.last_error = error
        self.readonly_calls = 0
        self.normal_calls = 0
        self.closed = False

    def read_all_readonly(self):
        self.readonly_calls += 1
        return self.records

    def read_all(self):
        self.normal_calls += 1
        raise AssertionError("writable/schema-initializing read path must not be used")

    def close(self):
        self.closed = True


def test_run_preflight_uses_exact_venue_and_readonly_store_method(monkeypatch):
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", "postgres://test")
    captured = {}
    store = _FakeStore([_record("OKX")])

    def factory(dsn, **kwargs):
        captured["dsn"] = dsn
        captured.update(kwargs)
        return store

    code, report = run_preflight(venue="OKX", store_factory=factory)
    assert code == 0
    assert report["status"] == "PASS"
    assert captured == {
        "dsn": "postgres://test",
        "evidence_type": "PAPER_LAB_STATE_OKX",
        "max_records": 1,
    }
    assert store.readonly_calls == 1
    assert store.normal_calls == 0
    assert store.closed is True


def test_read_error_is_not_misreported_as_missing_snapshot(monkeypatch):
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", "postgres://test")
    store = _FakeStore([], error="database unavailable")
    code, report = run_preflight(venue="BYBIT", store_factory=lambda *_a, **_k: store)
    assert code == 3
    assert report["status"] == "READ_ERROR"
    assert report["reason"] == "PAPER_LAB_STATE_READ_ONLY_PREFLIGHT_FAILED"
    assert store.closed is True
