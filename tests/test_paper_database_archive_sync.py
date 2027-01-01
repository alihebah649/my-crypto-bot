from __future__ import annotations

import json

import pytest

from core.paper_database_archive_sync import (
    _json_text,
    _same_database,
    archive_database_url_from_env,
    archive_sync_interval_seconds,
    start_paper_archive_sync_worker,
    sync_render_database_to_archive,
    _sync_position_history,
)


def test_archive_dsn_is_separate_and_never_falls_back_to_runtime_dsn(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://render-user:secret@render/db")
    monkeypatch.delenv("PAPER_ARCHIVE_DATABASE_URL", raising=False)
    assert archive_database_url_from_env() is None

    monkeypatch.setenv(
        "PAPER_ARCHIVE_DATABASE_URL",
        "postgresql://archive-user:secret@ep-example.neon.tech/archive",
    )
    assert archive_database_url_from_env().endswith("/archive")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 6 * 60 * 60),
        ("60", 60 * 60),
        ("300", 60 * 60),
        ("999999", 24 * 60 * 60),
        ("not-an-int", 6 * 60 * 60),
    ],
)
def test_archive_sync_interval_is_bounded(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("PAPER_ARCHIVE_SYNC_INTERVAL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("PAPER_ARCHIVE_SYNC_INTERVAL_SECONDS", raw)
    assert archive_sync_interval_seconds() == expected


def test_same_database_detection_ignores_credentials():
    left = "postgresql://first:password@ep-example.neon.tech:5432/archive?sslmode=require"
    right = "postgresql://second:other@ep-example.neon.tech:5432/archive?sslmode=verify-full"
    assert _same_database(left, right)


def test_different_render_and_neon_databases_are_not_equal():
    render = "postgresql://render-user:secret@dpg-example-a.frankfurt-postgres.render.com/paper"
    neon = "postgresql://neon-user:secret@ep-example.neon.tech/paper"
    assert not _same_database(render, neon)


def test_sync_refuses_to_copy_a_database_onto_itself():
    dsn = "postgresql://user:secret@ep-example.neon.tech/paper"
    with pytest.raises(ValueError, match="different databases"):
        sync_render_database_to_archive(
            dsn,
            dsn,
            source_id="srv-example",
        )


def test_worker_is_not_started_until_both_databases_are_configured(monkeypatch):
    monkeypatch.delenv("PAPER_ARCHIVE_DATABASE_URL", raising=False)
    worker = start_paper_archive_sync_worker(
        source_url="postgresql://user:secret@render.example/db",
        source_id="srv-example",
    )
    assert worker is None


def test_worker_refuses_missing_stable_source_identity(monkeypatch):
    monkeypatch.setenv(
        "PAPER_ARCHIVE_DATABASE_URL",
        "postgresql://user:secret@ep-example.neon.tech/archive",
    )
    worker = start_paper_archive_sync_worker(
        source_url="postgresql://user:secret@render.example/local",
        source_id="",
    )
    assert worker is None


def test_bootstrap_venue_filter_keeps_each_exchange_in_its_own_database():
    from core.paper_database_archive_bootstrap import _venue_filter

    okx_sql, okx_params = _venue_filter("OKX")
    bybit_sql, bybit_params = _venue_filter("BYBIT")
    main_sql, main_params = _venue_filter("MAIN")

    okx_pattern = r"(^|_)OKX(_|$)"
    bybit_pattern = r"(^|_)BYBIT(_|$)"

    # OKX receives only OKX-tagged evidence; BYBIT receives only BYBIT-tagged
    # evidence. MAIN keeps its legacy/main rows while excluding both hosted
    # exchange namespaces. No platform imports another platform's evidence.
    assert okx_sql == "evidence_type ~* %s"
    assert okx_params == (okx_pattern,)
    assert bybit_sql == "evidence_type ~* %s"
    assert bybit_params == (bybit_pattern,)
    assert "NOT (" in main_sql
    assert main_params == (okx_pattern, bybit_pattern)


def test_bootstrap_rejects_unknown_venue():
    from core.paper_database_archive_bootstrap import _venue_filter

    with pytest.raises(ValueError, match="venue must be"):
        _venue_filter("BINANCE")


def test_jsonb_payloads_are_serialized_explicitly():
    assert json.loads(_json_text({"cash": 1000.0, "positions": []})) == {
        "cash": 1000.0,
        "positions": [],
    }


def test_jsonb_payload_serializer_rejects_non_finite_values():
    with pytest.raises(ValueError):
        _json_text({"cash": float("nan")})


def test_same_postgres_database_normalizes_default_port_and_scheme():
    left = "postgres://user:secret@db.example.com/archive"
    right = "postgresql://other:password@db.example.com:5432/archive?sslmode=require"
    assert _same_database(left, right)



class _ArchiveSyncFakeCursor:
    def __init__(self, connection, name=None):
        self.connection = connection
        self.name = name
        self.itersize = None
        self.query = ""
        self.params = None
        self._fetchone = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        self.query = query
        self.params = params
        self.connection.calls.append((query, params))
        if "to_regclass" in query:
            self._fetchone = ("public.paper_position_history",)
        elif "SELECT last_timestamp" in query:
            self._fetchone = None

    def fetchone(self):
        return self._fetchone

    def fetchmany(self, size):
        return []

    def executemany(self, query, rows):
        self.connection.calls.append((query, rows))


class _ArchiveSyncFakeConnection:
    def __init__(self):
        self.calls = []
        self.last_cursor = None

    def cursor(self, name=None):
        self.last_cursor = _ArchiveSyncFakeCursor(self, name=name)
        return self.last_cursor


def test_position_history_sync_casts_infinity_fallback_to_timestamp():
    source = _ArchiveSyncFakeConnection()
    archive = _ArchiveSyncFakeConnection()

    assert _sync_position_history(
        source,
        archive,
        source_id="srv-venue-example",
        batch_size=500,
    ) == 0

    # Venue labs have an empty but provisioned position-history table and no
    # history cursor. The fallback is the text literal "-infinity"; cast it
    # explicitly before subtracting the five-minute overlap interval.
    assert "updated_at >= %s::timestamptz - INTERVAL '5 minutes'" in source.last_cursor.query
    assert source.last_cursor.params == ("-infinity",)
