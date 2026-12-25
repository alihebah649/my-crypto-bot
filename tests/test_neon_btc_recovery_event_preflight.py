from __future__ import annotations

from copy import deepcopy
import sys
from types import ModuleType

from core.paper_btc_recovery_events import EVIDENCE_TYPE, build_btc_recovery_event
from scripts.neon_btc_recovery_event_preflight import run_preflight


class _Store:
    def __init__(self, rows=None, *, error=None):
        self.evidence_type = EVIDENCE_TYPE
        self.rows = deepcopy(rows)
        self.last_error = error
        self.read_calls = 0
        self.closed = False

    def read_all_readonly(self):
        self.read_calls += 1
        return deepcopy(self.rows)

    def close(self):
        self.closed = True


def _event():
    record = build_btc_recovery_event(
        position_id="paper-preflight-position",
        event_type="ELIGIBILITY_CONFIRMED",
        event_at="2026-12-24T12:00:00+00:00",
        context={
            "eligible": True,
            "pnl_percent": -0.8,
            "swing_score": 88.0,
            "rsi5m": 42.0,
            "btc_crashing": False,
            "swing_signal": "BUY",
            "mtf_aligned_bullish": True,
            "ema100_trend": True,
        },
    )
    record["event_sequence"] = 1
    return record


def _allow_psycopg_import(monkeypatch):
    # The runner checks the installed driver before constructing a store.
    monkeypatch.setitem(sys.modules, "psycopg", ModuleType("psycopg"))


def test_preflight_requires_explicit_evidence_dsn_and_ignores_database_url(
    monkeypatch,
):
    monkeypatch.delenv("PAPER_EVIDENCE_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgres://must-not-be-used")
    called = []

    code, report = run_preflight(
        store_factory=lambda *args, **kwargs: called.append((args, kwargs))
    )

    assert code == 3
    assert report["reason"] == "PAPER_EVIDENCE_DATABASE_URL_NOT_CONFIGURED"
    assert report["read_only"] is True
    assert "must-not-be-used" not in str(report)
    assert called == []


def test_clean_history_returns_pass_and_closes_store(monkeypatch):
    _allow_psycopg_import(monkeypatch)
    monkeypatch.setenv(
        "PAPER_EVIDENCE_DATABASE_URL",
        "postgres://secret@example.invalid/neon",
    )
    store = _Store([_event()])
    factory_calls = []

    def factory(dsn, *, evidence_type):
        factory_calls.append((dsn, evidence_type))
        return store

    code, report = run_preflight(store_factory=factory)

    assert code == 0
    assert report["status"] == "READY_FOR_INDEX"
    assert report["reason"] == "BTC_RECOVERY_EVENT_HISTORY_READ_ONLY_CHECKS_PASSED"
    assert report["evidence_type"] == EVIDENCE_TYPE
    assert report["row_count"] == 1
    assert report["sequence_gap_count"] == 0
    assert report["read_only"] is True
    assert report["credentials_suppressed"] is True
    assert "secret" not in str(report)
    assert factory_calls == [
        ("postgres://secret@example.invalid/neon", EVIDENCE_TYPE)
    ]
    assert store.read_calls == 1
    assert store.closed is True


def test_corrupt_history_returns_blocked_without_exposing_record_data(monkeypatch):
    _allow_psycopg_import(monkeypatch)
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", "postgres://hidden")
    malformed = _event()
    malformed["event_sequence"] = True
    store = _Store([malformed])

    code, report = run_preflight(store_factory=lambda *args, **kwargs: store)

    assert code == 2
    assert report["status"] == "BLOCKED_INVALID_SEQUENCE"
    assert report["invalid_sequence_rows"] == 1
    assert "paper-preflight-position" not in str(report)
    assert store.closed is True


def test_missing_history_result_fails_closed(monkeypatch):
    _allow_psycopg_import(monkeypatch)
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", "postgres://hidden")
    store = _Store(None)

    code, report = run_preflight(store_factory=lambda *args, **kwargs: store)

    assert code == 2
    assert report["status"] == "BLOCKED_HISTORY_INTEGRITY"
    assert store.closed is True


def test_database_read_error_returns_infrastructure_failure(monkeypatch):
    _allow_psycopg_import(monkeypatch)
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", "postgres://hidden")
    store = _Store([], error="database connection failed")

    code, report = run_preflight(store_factory=lambda *args, **kwargs: store)

    assert code == 3
    assert report["status"] == "READ_ERROR"
    assert report["reason"] == "BTC_RECOVERY_EVENT_HISTORY_PREFLIGHT_BLOCKED"
    assert store.closed is True


def test_store_constructor_error_never_leaks_dsn(monkeypatch):
    _allow_psycopg_import(monkeypatch)
    monkeypatch.setenv(
        "PAPER_EVIDENCE_DATABASE_URL",
        "postgres://private-user:private-password@example.invalid/neon",
    )

    def fail_factory(*args, **kwargs):
        raise RuntimeError("connection failed for postgres://private-user:private-password@example.invalid/neon")

    code, report = run_preflight(store_factory=fail_factory)

    assert code == 3
    assert report["reason"] == "BTC_RECOVERY_EVENT_PREFLIGHT_FAILED"
    assert report["error_type"] == "RuntimeError"
    assert "private-password" not in str(report)
    assert "private-user" not in str(report)
