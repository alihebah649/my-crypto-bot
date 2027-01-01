"""Low-frequency, incremental archive sync from per-service Render Postgres to Neon.

The service database is authoritative for runtime operation. Neon is an archive
and research destination only; this module is deliberately not imported by any
strategy, risk, execution, or Trade Manager decision path.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit


LOGGER = logging.getLogger("PaperDatabaseArchive")
DEFAULT_INTERVAL_SECONDS = 6 * 60 * 60
MIN_INTERVAL_SECONDS = 60 * 60
MAX_INTERVAL_SECONDS = 24 * 60 * 60
DEFAULT_BATCH_SIZE = 500
_RUNTIME_TABLES = (
    "paper_runtime_state",
    "paper_position_history",
    "paper_position_history_meta",
)


@dataclass(slots=True)
class ArchiveSyncResult:
    source_id: str
    status: str
    tables: dict[str, int] = field(default_factory=dict)
    reason: str | None = None


def archive_database_url_from_env() -> str | None:
    """Neon destination DSN. Never fall back to DATABASE_URL."""
    value = str(os.getenv("PAPER_ARCHIVE_DATABASE_URL") or "").strip()
    return value or None


def archive_sync_interval_seconds() -> int:
    raw = os.getenv("PAPER_ARCHIVE_SYNC_INTERVAL_SECONDS")
    try:
        value = int(raw) if raw is not None else DEFAULT_INTERVAL_SECONDS
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_INTERVAL_SECONDS
    return max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, value))


def _database_identity(dsn: str) -> tuple[str, str, str, str]:
    parsed = urlsplit(str(dsn or "").strip())
    scheme = (parsed.scheme or "").lower()
    if scheme in {"postgres", "postgresql"}:
        scheme = "postgresql"
    return (
        scheme,
        (parsed.hostname or "").lower(),
        str(parsed.port or 5432),
        (parsed.path or "").rstrip("/"),
    )


def _same_database(source_url: str, archive_url: str) -> bool:
    return bool(source_url and archive_url) and (
        _database_identity(source_url) == _database_identity(archive_url)
    )


def _json_text(value: Any) -> str:
    """Serialize decoded JSONB values for an explicit PostgreSQL ::jsonb cast."""
    if isinstance(value, str):
        # JSONB drivers may return either decoded objects or raw JSON text.
        json.loads(value)
        return value
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _connect(dsn: str, connect_factory: Callable[..., Any] | None = None):
    if connect_factory is not None:
        return connect_factory(dsn)
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - exercised in deployment
        raise RuntimeError("psycopg is required for Paper archive synchronization") from exc
    return psycopg.connect(dsn, connect_timeout=8, application_name="paper-archive-sync")


def _target_schema(connection: Any) -> None:
    statements = (
        """
        CREATE TABLE IF NOT EXISTS paper_evidence (
            id BIGSERIAL PRIMARY KEY,
            evidence_type TEXT NOT NULL,
            identity_key TEXT NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            payload JSONB NOT NULL,
            UNIQUE (evidence_type, identity_key)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_paper_evidence_type_recorded
        ON paper_evidence (evidence_type, recorded_at, id)
        """,
        """
        CREATE TABLE IF NOT EXISTS paper_runtime_state (
            state_key TEXT PRIMARY KEY,
            schema_version INTEGER NOT NULL,
            payload JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS paper_position_history (
            state_key TEXT NOT NULL,
            position_id TEXT NOT NULL,
            payload JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (state_key, position_id)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_paper_evidence_recorded_id
        ON paper_evidence (recorded_at, id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_paper_position_history_updated
        ON paper_position_history (updated_at, state_key, position_id)
        """,
        """
        CREATE TABLE IF NOT EXISTS paper_position_history_meta (
            state_key TEXT PRIMARY KEY,
            complete BOOLEAN NOT NULL DEFAULT FALSE,
            record_count BIGINT NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS paper_archive_sync_cursor (
            source_id TEXT NOT NULL,
            table_name TEXT NOT NULL,
            last_timestamp TIMESTAMPTZ NOT NULL,
            last_numeric BIGINT NOT NULL DEFAULT 0,
            last_text TEXT NOT NULL DEFAULT '',
            last_text2 TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (source_id, table_name)
        )
        """,
    )
    with connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
    connection.commit()


def _source_table_exists(connection: Any, table_name: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", (f"public.{table_name}",))
        row = cursor.fetchone()
    return bool(row and row[0])


def _assert_local_bootstrap_complete(source: Any, source_id: str) -> None:
    """Never archive from a fresh empty database before its Neon seed is restored."""
    if not _source_table_exists(source, "paper_archive_bootstrap"):
        raise RuntimeError("PAPER_ARCHIVE_BOOTSTRAP_NOT_COMPLETE")
    with source.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1
            FROM paper_archive_bootstrap
            WHERE source_id = %s AND status = 'COMPLETE'
            LIMIT 1
            """,
            (source_id,),
        )
        if cursor.fetchone() is None:
            raise RuntimeError("PAPER_ARCHIVE_BOOTSTRAP_NOT_COMPLETE")


def _read_cursor(
    archive: Any, source_id: str, table_name: str
) -> tuple[Any, int, str, str] | None:
    with archive.cursor() as cursor:
        cursor.execute(
            """
            SELECT last_timestamp, last_numeric, last_text, last_text2
            FROM paper_archive_sync_cursor
            WHERE source_id = %s AND table_name = %s
            """,
            (source_id, table_name),
        )
        row = cursor.fetchone()
    return tuple(row) if row else None


def _write_cursor(
    archive: Any,
    source_id: str,
    table_name: str,
    timestamp: Any,
    numeric: int = 0,
    text: str = "",
    text2: str = "",
) -> None:
    with archive.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO paper_archive_sync_cursor
                (source_id, table_name, last_timestamp, last_numeric,
                 last_text, last_text2, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (source_id, table_name) DO UPDATE SET
                last_timestamp = EXCLUDED.last_timestamp,
                last_numeric = EXCLUDED.last_numeric,
                last_text = EXCLUDED.last_text,
                last_text2 = EXCLUDED.last_text2,
                updated_at = NOW()
            """,
            (source_id, table_name, timestamp, numeric, text, text2),
        )


def _sync_evidence(
    source: Any,
    archive: Any,
    source_id: str,
    batch_size: int,
) -> int:
    if not _source_table_exists(source, "paper_evidence"):
        return 0
    cursor_state = _read_cursor(archive, source_id, "paper_evidence")
    last_timestamp, last_id = (
        (cursor_state[0], int(cursor_state[1]))
        if cursor_state else ("-infinity", 0)
    )
    total = 0
    with source.cursor(name=f"paper_evidence_{threading.get_ident()}") as reader:
        reader.itersize = batch_size
        reader.execute(
            """
            SELECT id, evidence_type, identity_key, recorded_at, payload
            FROM paper_evidence
            WHERE (recorded_at, id) > (%s, %s)
            ORDER BY recorded_at, id
            """,
            (last_timestamp, last_id),
        )
        while True:
            rows = reader.fetchmany(batch_size)
            if not rows:
                break
            with archive.cursor() as writer:
                writer.executemany(
                    """
                    INSERT INTO paper_evidence
                        (evidence_type, identity_key, recorded_at, payload)
                    VALUES (%s, %s, %s, %s::jsonb)
                    ON CONFLICT (evidence_type, identity_key) DO UPDATE SET
                        recorded_at = EXCLUDED.recorded_at,
                        payload = EXCLUDED.payload
                    WHERE EXCLUDED.recorded_at > paper_evidence.recorded_at
                    """,
                    [(row[1], row[2], row[3], _json_text(row[4])) for row in rows],
                )
                last = rows[-1]
                _write_cursor(
                    archive, source_id, "paper_evidence",
                    last[3], int(last[0]), "", "",
                )
            archive.commit()
            total += len(rows)
    return total


def _sync_runtime_state(source: Any, archive: Any) -> int:
    if not _source_table_exists(source, "paper_runtime_state"):
        return 0
    with source.cursor() as reader:
        reader.execute(
            """
            SELECT state_key, schema_version, payload, updated_at
            FROM paper_runtime_state
            """
        )
        rows = reader.fetchall()
    if not rows:
        return 0
    with archive.cursor() as writer:
        writer.executemany(
            """
            INSERT INTO paper_runtime_state
                (state_key, schema_version, payload, updated_at)
            VALUES (%s, %s, %s::jsonb, %s)
            ON CONFLICT (state_key) DO UPDATE SET
                schema_version = EXCLUDED.schema_version,
                payload = EXCLUDED.payload,
                updated_at = EXCLUDED.updated_at
            WHERE EXCLUDED.updated_at > paper_runtime_state.updated_at
            """,
            [
                (row[0], row[1], _json_text(row[2]), row[3])
                for row in rows
            ],
        )
    archive.commit()
    return len(rows)


def _sync_position_history(
    source: Any,
    archive: Any,
    source_id: str,
    batch_size: int,
) -> int:
    if not _source_table_exists(source, "paper_position_history"):
        return 0
    cursor_state = _read_cursor(archive, source_id, "paper_position_history")
    last_timestamp = cursor_state[0] if cursor_state else "-infinity"
    total = 0
    with source.cursor(name=f"paper_position_history_{threading.get_ident()}") as reader:
        reader.itersize = batch_size
        reader.execute(
            """
            SELECT state_key, position_id, payload, updated_at
            FROM paper_position_history
            -- Re-read a short overlap window to avoid losing rows that share
            -- PostgreSQL transaction timestamps but have lexically lower IDs.
            WHERE updated_at >= %s::timestamptz - INTERVAL '5 minutes'
            ORDER BY updated_at, state_key, position_id
            """,
            (last_timestamp,),
        )
        while True:
            rows = reader.fetchmany(batch_size)
            if not rows:
                break
            with archive.cursor() as writer:
                writer.executemany(
                    """
                    INSERT INTO paper_position_history
                        (state_key, position_id, payload, updated_at)
                    VALUES (%s, %s, %s::jsonb, %s)
                    ON CONFLICT (state_key, position_id) DO UPDATE SET
                        payload = EXCLUDED.payload,
                        updated_at = EXCLUDED.updated_at
                    WHERE EXCLUDED.updated_at > paper_position_history.updated_at
                    """,
                    [(row[0], row[1], _json_text(row[2]), row[3]) for row in rows],
                )
                last = rows[-1]
                _write_cursor(
                    archive, source_id, "paper_position_history",
                    last[3], 0, str(last[0]), str(last[1]),
                )
            archive.commit()
            total += len(rows)
    return total


def _sync_history_manifests(source: Any, archive: Any) -> int:
    if not _source_table_exists(source, "paper_position_history_meta"):
        return 0
    with source.cursor() as reader:
        reader.execute(
            """
            SELECT state_key, complete, record_count
            FROM paper_position_history_meta
            """
        )
        rows = reader.fetchall()
    if not rows:
        return 0
    # A fully bootstrapped local history archive is authoritative for this
    # state_key, so its manifest count is already the total count to preserve
    # in Neon. Avoid a repeated full COUNT(*) scan of Neon on every sync.
    with archive.cursor() as writer:
        writer.executemany(
            """
            INSERT INTO paper_position_history_meta
                (state_key, complete, record_count, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (state_key) DO UPDATE SET
                complete = paper_position_history_meta.complete OR EXCLUDED.complete,
                record_count = GREATEST(
                    paper_position_history_meta.record_count,
                    EXCLUDED.record_count
                ),
                updated_at = NOW()
            WHERE (EXCLUDED.complete AND NOT paper_position_history_meta.complete)
               OR EXCLUDED.record_count > paper_position_history_meta.record_count
            """,
            [(key, bool(complete), int(count)) for key, complete, count in rows],
        )
    archive.commit()
    return len(rows)

def sync_render_database_to_archive(
    source_url: str,
    archive_url: str,
    *,
    source_id: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
    connect_factory: Callable[..., Any] | None = None,
) -> ArchiveSyncResult:
    """Incrementally archive a Render service database into Neon.

    Existing Neon evidence is never truncated. Mutable snapshots are updated
    only when the source carries a newer timestamp. Evidence/history rows are
    idempotent and resumed from cursors committed with each successful batch.
    """
    source_key = str(source_id or "").strip()
    if not source_key:
        raise ValueError("source_id is required for archive synchronization")
    if not source_url or not archive_url:
        raise ValueError("both source and archive database URLs are required")
    if _same_database(source_url, archive_url):
        raise ValueError("source and archive must be different databases")
    limit = max(1, min(2_000, int(batch_size)))

    source = archive = None
    try:
        source = _connect(source_url, connect_factory)
        archive = _connect(archive_url, connect_factory)
        with source.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        _assert_local_bootstrap_complete(source, source_key)
        # The archive schema is provisioned once, not re-created on every
        # low-frequency sync cycle. This avoids repeat catalog DDL on Neon.
        if not _source_table_exists(archive, "paper_archive_sync_cursor"):
            _target_schema(archive)
        counts: dict[str, int] = {}
        counts["paper_evidence"] = _sync_evidence(source, archive, source_key, limit)
        counts["paper_runtime_state"] = _sync_runtime_state(source, archive)
        counts["paper_position_history"] = _sync_position_history(
            source, archive, source_key, limit
        )
        counts["paper_position_history_meta"] = _sync_history_manifests(source, archive)
        source.commit()
        return ArchiveSyncResult(source_id=source_key, status="SYNCED", tables=counts)
    except Exception as exc:
        if source is not None:
            try:
                source.rollback()
            except Exception:
                pass
        if archive is not None:
            try:
                archive.rollback()
            except Exception:
                pass
        raise RuntimeError(
            f"Paper archive synchronization failed: {type(exc).__name__}"
        ) from exc
    finally:
        for connection in (source, archive):
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


def start_paper_archive_sync_worker(
    *,
    source_url: str | None = None,
    archive_url: str | None = None,
    source_id: str | None = None,
    logger: logging.Logger | None = None,
    stop_event: threading.Event | None = None,
) -> threading.Thread | None:
    """Start one low-frequency daemon worker when both DSNs are configured."""
    local_url = str(source_url or "").strip()
    remote_url = str(archive_url or archive_database_url_from_env() or "").strip()
    service_id = str(source_id or os.getenv("RENDER_SERVICE_ID") or "").strip()
    if not local_url or not remote_url:
        return None
    if not service_id:
        (logger or LOGGER).warning(
            "[PAPER-ARCHIVE] disabled: RENDER_SERVICE_ID/source_id is missing"
        )
        return None
    if _same_database(local_url, remote_url):
        (logger or LOGGER).error(
            "[PAPER-ARCHIVE] disabled: source and archive resolve to the same database"
        )
        return None

    log = logger or LOGGER
    interval = archive_sync_interval_seconds()
    stop = stop_event or threading.Event()

    def run() -> None:
        log.info(
            "[PAPER-ARCHIVE] worker started source_id=%s interval_seconds=%s",
            service_id,
            interval,
        )
        while not stop.is_set():
            try:
                result = sync_render_database_to_archive(
                    local_url, remote_url, source_id=service_id
                )
                log.info(
                    "[PAPER-ARCHIVE] sync complete source_id=%s tables=%s",
                    service_id,
                    result.tables,
                )
            except Exception as exc:
                # Neon may be suspended or unavailable. Keep Render as the
                # operational source of truth and retry on the next interval.
                log.warning(
                    "[PAPER-ARCHIVE] sync deferred source_id=%s error=%s",
                    service_id,
                    str(exc)[:240],
                )
            stop.wait(interval)

    thread = threading.Thread(
        target=run,
        daemon=True,
        name=f"paper-archive-{service_id[-8:]}",
    )
    thread.start()
    return thread


__all__ = [
    "ArchiveSyncResult",
    "archive_database_url_from_env",
    "archive_sync_interval_seconds",
    "start_paper_archive_sync_worker",
    "sync_render_database_to_archive",
]
