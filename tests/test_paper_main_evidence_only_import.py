from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.paper_main_evidence_only_import import (
    EXPECTED_MAIN_POSTGRES_ID,
    EXPECTED_MAIN_SERVICE_ID,
    _copy_and_verify_batch,
    _update_digest,
    import_main_evidence_only_from_archive,
    run_main_evidence_only_import_from_environment,
)


class _BatchCursor:
    def __init__(self, connection):
        self.connection = connection
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def executemany(self, sql, rows):
        self.connection.writes.append((sql, list(rows)))

    def execute(self, sql, params=None):
        self.connection.verifications.append((sql, params))
        self.row = (self.connection.verified_count,)

    def fetchone(self):
        return self.row


class _BatchConnection:
    def __init__(self, verified_count):
        self.verified_count = verified_count
        self.writes = []
        self.verifications = []
        self.commits = 0

    def cursor(self, **kwargs):
        return _BatchCursor(self)

    def commit(self):
        self.commits += 1


def _row(identity="capture-1"):
    return (
        "ENTRY_V2_CAPTURE",
        identity,
        datetime(2026, 10, 6, tzinfo=timezone.utc),
        {"capture_id": identity, "score": 67},
    )


def test_environment_import_is_off_by_default(monkeypatch):
    monkeypatch.delenv("PAPER_MAIN_EVIDENCE_ONLY_IMPORT_ON_START", raising=False)
    monkeypatch.setattr(
        "core.paper_main_evidence_only_import.import_main_evidence_only_from_archive",
        lambda *args, **kwargs: pytest.fail("database import must not run while disabled"),
    )
    assert run_main_evidence_only_import_from_environment() is None


def test_environment_import_rejects_a_non_main_service(monkeypatch):
    monkeypatch.setenv("PAPER_MAIN_EVIDENCE_ONLY_IMPORT_ON_START", "1")
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-not-main")
    monkeypatch.setenv("PAPER_RENDER_POSTGRES_ID", EXPECTED_MAIN_POSTGRES_ID)
    with pytest.raises(RuntimeError, match="WRONG_RENDER_SERVICE"):
        run_main_evidence_only_import_from_environment()


def test_environment_import_rejects_a_different_render_database(monkeypatch):
    monkeypatch.setenv("PAPER_MAIN_EVIDENCE_ONLY_IMPORT_ON_START", "1")
    monkeypatch.setenv("RENDER_SERVICE_ID", EXPECTED_MAIN_SERVICE_ID)
    monkeypatch.setenv("PAPER_RENDER_POSTGRES_ID", "dpg-not-main")
    with pytest.raises(RuntimeError, match="WRONG_RENDER_DATABASE"):
        run_main_evidence_only_import_from_environment()


def test_environment_import_refuses_existing_full_account_bootstrap(monkeypatch):
    monkeypatch.setenv("PAPER_MAIN_EVIDENCE_ONLY_IMPORT_ON_START", "1")
    monkeypatch.setenv("RENDER_SERVICE_ID", EXPECTED_MAIN_SERVICE_ID)
    monkeypatch.setenv("PAPER_RENDER_POSTGRES_ID", EXPECTED_MAIN_POSTGRES_ID)
    monkeypatch.setenv("PAPER_ARCHIVE_BOOTSTRAP_ON_START", "1")
    with pytest.raises(RuntimeError, match="FULL_BOOTSTRAP_ENABLED"):
        run_main_evidence_only_import_from_environment()


def test_copy_batch_does_not_overwrite_conflicting_existing_evidence():
    local = _BatchConnection(verified_count=1)
    verified = _copy_and_verify_batch(local, [_row()])

    assert verified == 1
    insert_sql, insert_rows = local.writes[0]
    assert "ON CONFLICT (evidence_type, identity_key) DO NOTHING" in insert_sql
    assert "DO UPDATE" not in insert_sql
    assert insert_rows[0][0:2] == ("ENTRY_V2_CAPTURE", "capture-1")
    verify_sql, _ = local.verifications[0]
    assert "target.payload = source.payload" in verify_sql
    assert "paper_runtime_state" not in insert_sql + verify_sql
    assert "paper_position_history" not in insert_sql + verify_sql


def test_copy_batch_fails_closed_when_an_existing_identity_differs():
    local = _BatchConnection(verified_count=0)
    with pytest.raises(RuntimeError, match="ROW_CONFLICT_OR_VERIFY_MISMATCH"):
        _copy_and_verify_batch(local, [_row()])


def test_main_evidence_digest_is_stable_for_same_ordered_rows():
    import hashlib

    left = hashlib.sha256()
    right = hashlib.sha256()
    row = _row()
    _update_digest(left, row)
    _update_digest(right, row)
    assert left.hexdigest() == right.hexdigest()


@pytest.mark.parametrize(
    ("archive_url", "local_url", "message"),
    [
        (
            "postgresql://u:p@ep-example.neon.tech/db",
            "postgresql://u:p@ep-example.neon.tech/db",
            "different",
        ),
        (
            "postgresql://u:p@not-neon.example/db",
            "postgresql://u:p@dpg-example.render.com/db",
            "Neon",
        ),
        (
            "postgresql://u:p@ep-example.neon.tech/db",
            "postgresql://u:p@ep-other.neon.tech/db",
            "must not be Neon",
        ),
    ],
)
def test_import_rejects_invalid_source_or_destination_before_connecting(
    monkeypatch, archive_url, local_url, message
):
    monkeypatch.setattr(
        "core.paper_main_evidence_only_import._connect",
        lambda *args, **kwargs: pytest.fail("invalid DSNs must be rejected before connecting"),
    )
    with pytest.raises(ValueError, match=message):
        import_main_evidence_only_from_archive(
            archive_url,
            local_url,
            source_id="srv-main-example",
        )
