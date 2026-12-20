from __future__ import annotations

from datetime import datetime, timezone
import gzip
import hashlib
import json

import pytest

from core.paper_database_r2_backup import (
    FORMAT_VERSION,
    TABLE_SPECS,
    _config,
    _export_table,
    _interval_seconds,
    _keep_snapshots,
    _json_default,
    start_r2_backup_worker,
)


def test_r2_config_requires_bucket_scoped_credentials(monkeypatch):
    for key in (
        "PAPER_R2_ACCOUNT_ID",
        "PAPER_R2_ACCESS_KEY_ID",
        "PAPER_R2_SECRET_ACCESS_KEY",
        "PAPER_R2_BUCKET",
    ):
        monkeypatch.delenv(key, raising=False)
    assert _config() is None

    monkeypatch.setenv("PAPER_R2_ACCOUNT_ID", "account")
    monkeypatch.setenv("PAPER_R2_ACCESS_KEY_ID", "access")
    monkeypatch.setenv("PAPER_R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("PAPER_R2_BUCKET", "paper-backups")
    assert _config()["bucket"] == "paper-backups"
    assert _config()["prefix"] == "my-halal-trading-bot"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 12 * 60 * 60),
        ("3600", 6 * 60 * 60),
        ("999999999", 7 * 24 * 60 * 60),
        ("bad", 12 * 60 * 60),
    ],
)
def test_r2_backup_interval_is_bounded(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("PAPER_R2_BACKUP_INTERVAL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("PAPER_R2_BACKUP_INTERVAL_SECONDS", raw)
    assert _interval_seconds() == expected


def test_r2_retention_keeps_at_least_two_verified_snapshots(monkeypatch):
    monkeypatch.setenv("PAPER_R2_KEEP_SNAPSHOTS", "1")
    assert _keep_snapshots() == 2
    monkeypatch.setenv("PAPER_R2_KEEP_SNAPSHOTS", "99")
    assert _keep_snapshots() == 4


def test_r2_worker_is_disabled_without_credentials(monkeypatch):
    for key in (
        "PAPER_R2_ACCOUNT_ID",
        "PAPER_R2_ACCESS_KEY_ID",
        "PAPER_R2_SECRET_ACCESS_KEY",
        "PAPER_R2_BUCKET",
    ):
        monkeypatch.delenv(key, raising=False)
    assert start_r2_backup_worker(
        source_url="postgresql://user:pass@render.example/db",
        source_id="srv-test",
        venue="MAIN",
    ) is None


def test_r2_backup_uses_an_explicit_allow_list_of_database_tables():
    assert set(TABLE_SPECS) == {
        "paper_evidence",
        "paper_runtime_state",
        "paper_position_history",
        "paper_position_history_meta",
        "paper_archive_bootstrap",
    }
    assert "password" not in " ".join(
        column for columns in TABLE_SPECS.values() for column in columns
    ).lower()
    assert FORMAT_VERSION == 1


def test_json_serializer_preserves_timestamps_and_decimals():
    timestamp = datetime(2026, 12, 20, tzinfo=timezone.utc)
    assert _json_default(timestamp) == timestamp.isoformat()
    from decimal import Decimal
    assert _json_default(Decimal("1.2300")) == "1.2300"


class _ExportCursor:
    def __init__(self, rows):
        self.rows = list(rows)
        self.offset = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params=None):
        self.offset = 0

    def fetchmany(self, size):
        batch = self.rows[self.offset:self.offset + size]
        self.offset += len(batch)
        return batch


class _ExportConnection:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self, name=None):
        return _ExportCursor(self.rows)


def test_export_table_creates_compressed_jsonl_with_sha256(tmp_path):
    timestamp = datetime(2026, 12, 20, tzinfo=timezone.utc)
    columns = ("id", "recorded_at", "payload")
    rows = [
        (1, timestamp, {"symbol": "BTCUSDT", "price": 88000.5}),
        (2, timestamp, {"symbol": "ETHUSDT", "price": 2900.25}),
    ]
    path = tmp_path / "paper_evidence.jsonl.gz"

    count, compressed_bytes, sha256 = _export_table(
        _ExportConnection(rows),
        "paper_evidence",
        columns,
        path,
    )

    raw = path.read_bytes()
    assert count == 2
    assert compressed_bytes == len(raw)
    assert sha256 == hashlib.sha256(raw).hexdigest()
    decoded = [json.loads(line) for line in gzip.decompress(raw).splitlines()]
    assert decoded[0]["payload"]["symbol"] == "BTCUSDT"
    assert decoded[1]["id"] == 2


class _StateCursor:
    def __init__(self, connection):
        self.connection = connection
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params=None):
        sql = " ".join(sql.lower().split())
        if "select state_key" in sql and "paper_archive_bootstrap" in sql:
            self.row = (self.connection.state_key,)
        elif "select count(*) from paper_runtime_state" in sql:
            self.row = (self.connection.runtime_count,)
        elif "select complete, record_count" in sql:
            self.row = (self.connection.history_complete, self.connection.history_expected)
        elif "select count(*) from paper_position_history" in sql:
            self.row = (self.connection.history_actual,)
        elif "select count(*)" in sql and "paper_evidence" in sql:
            self.row = (self.connection.venue_state_count,)
        else:
            raise AssertionError(f"Unexpected SQL: {sql}")

    def fetchone(self):
        return self.row


class _StateConnection:
    def __init__(self):
        self.state_key = "main-service"
        self.runtime_count = 1
        self.history_complete = True
        self.history_expected = 3
        self.history_actual = 3
        self.venue_state_count = 1

    def cursor(self, *args, **kwargs):
        return _StateCursor(self)


def test_main_backup_requires_runtime_state_and_complete_position_history():
    from core.paper_database_r2_backup import _verify_service_account_state

    connection = _StateConnection()
    _verify_service_account_state(connection, "srv-main", "MAIN")

    connection.history_actual = 2
    with pytest.raises(RuntimeError, match="MAIN_PAPER_POSITION_HISTORY_INCOMPLETE"):
        _verify_service_account_state(connection, "srv-main", "MAIN")


def test_venue_backup_requires_its_own_paper_lab_state_record():
    from core.paper_database_r2_backup import _verify_service_account_state

    connection = _StateConnection()
    _verify_service_account_state(connection, "srv-okx", "OKX")

    connection.venue_state_count = 0
    with pytest.raises(RuntimeError, match="BYBIT_PAPER_ACCOUNT_STATE_MISSING"):
        _verify_service_account_state(connection, "srv-bybit", "BYBIT")
