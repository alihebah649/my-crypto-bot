"""One-time, resumable bootstrap of a new Render Paper database from Neon."""
from __future__ import annotations

import os
import threading
from typing import Any, Callable

from core.paper_database_archive_sync import _connect, _same_database, _json_text, _target_schema
from core.postgres_evidence_store import safe_database_error


def _venue_filter(venue: str) -> tuple[str, tuple[Any, ...]]:
    normalized = str(venue or "").strip().upper()
    if normalized not in {"MAIN", "OKX", "BYBIT"}:
        raise ValueError("venue must be MAIN, OKX, or BYBIT")
    okx_pattern = r"(^|_)OKX(_|$)"
    bybit_pattern = r"(^|_)BYBIT(_|$)"
    if normalized == "OKX":
        return "evidence_type ~* %s", (okx_pattern,)
    if normalized == "BYBIT":
        return "evidence_type ~* %s", (bybit_pattern,)
    return "NOT (evidence_type ~* %s OR evidence_type ~* %s)", (
        okx_pattern,
        bybit_pattern,
    )


def _ensure_bootstrap_table(local: Any) -> None:
    with local.cursor() as cursor:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_archive_bootstrap (
                source_id TEXT NOT NULL,
                venue TEXT NOT NULL,
                state_key TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                evidence_rows BIGINT NOT NULL DEFAULT 0,
                runtime_rows BIGINT NOT NULL DEFAULT 0,
                history_rows BIGINT NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (source_id, venue)
            )
            """
        )
    local.commit()


def _bootstrap_status(local: Any, source_id: str, venue: str):
    with local.cursor() as cursor:
        cursor.execute(
            """
            SELECT status, state_key, evidence_rows, runtime_rows, history_rows
            FROM paper_archive_bootstrap
            WHERE source_id = %s AND venue = %s
            """,
            (source_id, venue),
        )
        return cursor.fetchone()


def _set_bootstrap_status(
    local: Any,
    source_id: str,
    venue: str,
    state_key: str,
    status: str,
    evidence_rows: int,
    runtime_rows: int,
    history_rows: int,
) -> None:
    with local.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO paper_archive_bootstrap
                (source_id, venue, state_key, status,
                 evidence_rows, runtime_rows, history_rows, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (source_id, venue) DO UPDATE SET
                state_key = EXCLUDED.state_key,
                status = EXCLUDED.status,
                evidence_rows = EXCLUDED.evidence_rows,
                runtime_rows = EXCLUDED.runtime_rows,
                history_rows = EXCLUDED.history_rows,
                updated_at = NOW()
            """,
            (
                source_id,
                venue,
                state_key,
                status,
                int(evidence_rows),
                int(runtime_rows),
                int(history_rows),
            ),
        )
    local.commit()


def _copy_evidence(
    archive: Any,
    local: Any,
    venue: str,
    batch_size: int,
) -> int:
    predicate, params = _venue_filter(venue)
    total = 0
    with archive.cursor(name=f"paper_bootstrap_evidence_{threading.get_ident()}") as reader:
        reader.itersize = batch_size
        reader.execute(
            f"""
            SELECT evidence_type, identity_key, recorded_at, payload
            FROM paper_evidence
            WHERE {predicate}
            ORDER BY recorded_at, id
            """,
            params,
        )
        while True:
            rows = reader.fetchmany(batch_size)
            if not rows:
                break
            with local.cursor() as writer:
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
                    [
                        (row[0], row[1], row[2], _json_text(row[3]))
                        for row in rows
                    ],
                )
            local.commit()
            total += len(rows)
    return total


def _copy_main_runtime_state(
    archive: Any,
    local: Any,
    state_key: str,
    batch_size: int,
) -> tuple[int, int]:
    runtime_rows = 0
    history_rows = 0
    with archive.cursor() as reader:
        reader.execute(
            """
            SELECT state_key, schema_version, payload, updated_at
            FROM paper_runtime_state
            WHERE state_key = %s
            """,
            (state_key,),
        )
        states = reader.fetchall()
    if states:
        with local.cursor() as writer:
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
                    for row in states
                ],
            )
        local.commit()
        runtime_rows = len(states)

    with archive.cursor(name=f"paper_bootstrap_history_{threading.get_ident()}") as reader:
        reader.itersize = batch_size
        reader.execute(
            """
            SELECT state_key, position_id, payload, updated_at
            FROM paper_position_history
            WHERE state_key = %s
            ORDER BY updated_at, position_id
            """,
            (state_key,),
        )
        while True:
            rows = reader.fetchmany(batch_size)
            if not rows:
                break
            with local.cursor() as writer:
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
                    [
                        (row[0], row[1], _json_text(row[2]), row[3])
                        for row in rows
                    ],
                )
            local.commit()
            history_rows += len(rows)

    with archive.cursor() as reader:
        reader.execute(
            """
            SELECT state_key, complete, record_count, updated_at
            FROM paper_position_history_meta
            WHERE state_key = %s
            """,
            (state_key,),
        )
        manifest = reader.fetchall()
    if manifest:
        with local.cursor() as writer:
            writer.executemany(
                """
                INSERT INTO paper_position_history_meta
                    (state_key, complete, record_count, updated_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (state_key) DO UPDATE SET
                    complete = EXCLUDED.complete,
                    record_count = EXCLUDED.record_count,
                    updated_at = EXCLUDED.updated_at
                WHERE EXCLUDED.updated_at > paper_position_history_meta.updated_at
                """,
                manifest,
            )
        local.commit()
    return runtime_rows, history_rows


def _verify_bootstrap_content(
    archive: Any,
    local: Any,
    venue: str,
    state_key: str,
) -> None:
    """Verify copied row counts and the durable account snapshot before startup."""
    predicate, params = _venue_filter(venue)
    with archive.cursor() as cursor:
        cursor.execute(
            f"SELECT COUNT(*) FROM paper_evidence WHERE {predicate}",
            params,
        )
        source_evidence_count = int(cursor.fetchone()[0])
    with local.cursor() as cursor:
        cursor.execute(
            f"SELECT COUNT(*) FROM paper_evidence WHERE {predicate}",
            params,
        )
        local_evidence_count = int(cursor.fetchone()[0])
    if local_evidence_count != source_evidence_count:
        raise RuntimeError("BOOTSTRAP_EVIDENCE_COUNT_MISMATCH")

    if venue in {"OKX", "BYBIT"}:
        state_type = f"PAPER_LAB_STATE_{venue}"
        with archive.cursor() as cursor:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM paper_evidence
                WHERE evidence_type = %s
                  AND identity_key = 'paper_venue_lab_runtime_v1'
                """,
                (state_type,),
            )
            source_state_count = int(cursor.fetchone()[0])
        with local.cursor() as cursor:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM paper_evidence
                WHERE evidence_type = %s
                  AND identity_key = 'paper_venue_lab_runtime_v1'
                """,
                (state_type,),
            )
            local_state_count = int(cursor.fetchone()[0])
        if source_state_count != 1 or local_state_count != 1:
            raise RuntimeError("VENUE_PAPER_STATE_BOOTSTRAP_MISSING")
        return

    with archive.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM paper_runtime_state WHERE state_key = %s",
            (state_key,),
        )
        source_runtime_count = int(cursor.fetchone()[0])
        cursor.execute(
            """
            SELECT complete, record_count
            FROM paper_position_history_meta
            WHERE state_key = %s
            """,
            (state_key,),
        )
        source_manifest = cursor.fetchone()
        cursor.execute(
            "SELECT COUNT(*) FROM paper_position_history WHERE state_key = %s",
            (state_key,),
        )
        source_history_count = int(cursor.fetchone()[0])
    with local.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM paper_runtime_state WHERE state_key = %s",
            (state_key,),
        )
        local_runtime_count = int(cursor.fetchone()[0])
        cursor.execute(
            """
            SELECT complete, record_count
            FROM paper_position_history_meta
            WHERE state_key = %s
            """,
            (state_key,),
        )
        local_manifest = cursor.fetchone()
        cursor.execute(
            "SELECT COUNT(*) FROM paper_position_history WHERE state_key = %s",
            (state_key,),
        )
        local_history_count = int(cursor.fetchone()[0])
    if source_runtime_count != 1 or local_runtime_count != 1:
        raise RuntimeError("MAIN_PAPER_RUNTIME_STATE_BOOTSTRAP_MISSING")
    if (
        not source_manifest
        or not bool(source_manifest[0])
        or not local_manifest
        or not bool(local_manifest[0])
        or int(source_manifest[1]) != source_history_count
        or int(local_manifest[1]) != local_history_count
        or source_history_count != local_history_count
    ):
        raise RuntimeError("MAIN_POSITION_HISTORY_BOOTSTRAP_INCOMPLETE")


def bootstrap_render_database_from_archive(
    archive_url: str,
    local_url: str,
    *,
    source_id: str,
    venue: str,
    state_key: str = "",
    batch_size: int = 500,
    connect_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Seed an empty Render DB from existing Neon records exactly once.

    A committed IN_PROGRESS marker makes interrupted transfers safely
    resumable. A completed marker makes subsequent deploys a no-op. The helper
    refuses to bootstrap over unmarked data in the destination.
    """
    source_key = str(source_id or "").strip()
    normalized_venue = str(venue or "").strip().upper()
    if not source_key:
        raise ValueError("source_id is required")
    _venue_filter(normalized_venue)
    if not archive_url or not local_url:
        raise ValueError("archive_url and local_url are required")
    if _same_database(archive_url, local_url):
        raise ValueError("archive and local must be different databases")
    normalized_state_key = str(state_key or "").strip()
    if normalized_venue == "MAIN" and not normalized_state_key:
        normalized_state_key = source_key
    limit = max(1, min(2_000, int(batch_size)))

    archive = local = None
    try:
        # Check the local completion marker first. Once bootstrapped, a normal
        # Render restart must not contact Neon merely to rediscover that fact.
        local = _connect(local_url, connect_factory)
        _target_schema(local)
        _ensure_bootstrap_table(local)
        prior = _bootstrap_status(local, source_key, normalized_venue)
        if prior and str(prior[0]).upper() == "COMPLETE":
            return {
                "status": "ALREADY_BOOTSTRAPPED",
                "venue": normalized_venue,
                "source_id": source_key,
                "evidence_rows": int(prior[2]),
                "runtime_rows": int(prior[3]),
                "history_rows": int(prior[4]),
            }
        if prior is None:
            with local.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM paper_evidence),
                        (SELECT COUNT(*) FROM paper_runtime_state),
                        (SELECT COUNT(*) FROM paper_position_history),
                        (SELECT COUNT(*) FROM paper_position_history_meta)
                    """
                )
                counts = cursor.fetchone()
            if any(int(value or 0) for value in (counts or ())):
                raise RuntimeError(
                    "DESTINATION_NOT_EMPTY_WITHOUT_BOOTSTRAP_MARKER"
                )
            _set_bootstrap_status(
                local, source_key, normalized_venue, normalized_state_key,
                "IN_PROGRESS", 0, 0, 0,
            )

        archive = _connect(archive_url, connect_factory)
        _target_schema(archive)
        with archive.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")

        evidence_rows = _copy_evidence(
            archive, local, normalized_venue, limit
        )
        runtime_rows = history_rows = 0
        if normalized_venue == "MAIN":
            runtime_rows, history_rows = _copy_main_runtime_state(
                archive, local, normalized_state_key, limit
            )
        _verify_bootstrap_content(
            archive, local, normalized_venue, normalized_state_key
        )
        # End the read-only Neon snapshot before writing its archive cursors.
        archive.commit()
        # Seed the destination-side watermarks with the rows just bootstrapped.
        # The first online archive pass then transfers only post-bootstrap changes.
        from core.paper_database_archive_sync import _write_cursor
        with local.cursor() as cursor:
            cursor.execute(
                "SELECT recorded_at, id FROM paper_evidence ORDER BY recorded_at DESC, id DESC LIMIT 1"
            )
            evidence_max = cursor.fetchone()
        if evidence_max:
            _write_cursor(
                archive, source_key, "paper_evidence",
                evidence_max[0], int(evidence_max[1]), "", "",
            )
        else:
            _write_cursor(
                archive, source_key, "paper_evidence",
                "-infinity", 0, "", "",
            )
        if normalized_venue == "MAIN":
            with local.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT updated_at, state_key, position_id
                    FROM paper_position_history
                    WHERE state_key = %s
                    ORDER BY updated_at DESC, state_key DESC, position_id DESC
                    LIMIT 1
                    """,
                    (normalized_state_key,),
                )
                history_max = cursor.fetchone()
            if history_max:
                _write_cursor(
                    archive, source_key, "paper_position_history",
                    history_max[0], 0, str(history_max[1]), str(history_max[2]),
                )
            else:
                _write_cursor(
                    archive, source_key, "paper_position_history",
                    "-infinity", 0, "", "",
                )
        archive.commit()
        _set_bootstrap_status(
            local, source_key, normalized_venue, normalized_state_key,
            "COMPLETE", evidence_rows, runtime_rows, history_rows,
        )
        return {
            "status": "BOOTSTRAPPED",
            "venue": normalized_venue,
            "source_id": source_key,
            "evidence_rows": evidence_rows,
            "runtime_rows": runtime_rows,
            "history_rows": history_rows,
        }
    except Exception as exc:
        if archive is not None:
            try:
                archive.rollback()
            except Exception:
                pass
        if local is not None:
            try:
                local.rollback()
            except Exception:
                pass
        raise RuntimeError(
            f"Paper archive bootstrap failed: {safe_database_error(exc)}"
        ) from None
    finally:
        for connection in (archive, local):
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


def bootstrap_from_environment(venue: str, *, logger=None) -> dict[str, Any] | None:
    """Run only when explicitly enabled; failures must stop unsafe empty startup."""
    enabled = str(os.getenv("PAPER_ARCHIVE_BOOTSTRAP_ON_START", "0")).strip().lower()
    if enabled not in {"1", "true", "yes", "on"}:
        return None
    from core.postgres_evidence_store import database_url_from_env
    archive_url = str(os.getenv("PAPER_ARCHIVE_DATABASE_URL") or "").strip()
    local_url = str(database_url_from_env() or "").strip()
    source_id = str(os.getenv("RENDER_SERVICE_ID") or "").strip()
    state_key = str(
        os.getenv("PAPER_RUNTIME_STATE_KEY") or source_id
    ).strip()
    log = logger or __import__("logging").getLogger("PaperDatabaseArchive")
    try:
        result = bootstrap_render_database_from_archive(
            archive_url,
            local_url,
            source_id=source_id,
            venue=venue,
            state_key=state_key,
        )
    except Exception as archive_error:
        log.error(
            "[PAPER-ARCHIVE-BOOTSTRAP] Neon restore failed venue=%s error=%s",
            str(venue or "").strip().upper(),
            type(archive_error).__name__,
        )
        raise RuntimeError(
            "PAPER_DATABASE_BOOTSTRAP_FAILED: Neon archive restore unavailable"
        ) from None
    else:
        result["recovery_source"] = "NEON"
        target_postgres_id = str(os.getenv("PAPER_RENDER_POSTGRES_ID") or "").strip()
        if target_postgres_id:
            try:
                from core.paper_database_rotation import mark_rotation_bootstrap_complete

                completed = mark_rotation_bootstrap_complete(
                    archive_url=archive_url,
                    source_id=source_id,
                    venue=venue,
                    target_postgres_id=target_postgres_id,
                )
                if completed:
                    log.info(
                        "[PAPER-DB-ROTATION] new Render database bootstrap verified venue=%s",
                        str(venue or "").strip().upper(),
                    )
            except Exception as rotation_error:
                # Bootstrap itself has already verified the new local account.
                # A missing lifecycle acknowledgement must not bypass that check.
                log.warning(
                    "[PAPER-DB-ROTATION] completion acknowledgement deferred venue=%s reason=%s",
                    str(venue or "").strip().upper(),
                    type(rotation_error).__name__,
                )
    log.info("[PAPER-ARCHIVE-BOOTSTRAP] %s", result)
    return result


__all__ = [
    "bootstrap_from_environment",
    "bootstrap_render_database_from_archive",
]
