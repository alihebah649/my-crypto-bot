"""Optional durable Postgres store for Paper/Shadow evidence.

The store is diagnostic-only. It is compatible with the append/read interface
used by the existing JSONL evidence stores, so enabling it does not change
strategy, risk, Trade Manager, or execution authority.

The database URL is supplied by the runtime environment and is never persisted
in the repository or returned by diagnostics.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from typing import Any, Callable, Iterable, Mapping

from .render_egress_metrics import record_postgres_query, record_postgres_read, record_postgres_write


class PostgresEvidenceStore:
    """Append-only, idempotent evidence store backed by Render Postgres."""

    SCHEMA_VERSION = 1

    def __init__(
        self,
        database_url: str,
        *,
        evidence_type: str,
        max_records: int = 50_000,
        connect_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not database_url:
            raise ValueError("database_url is required")
        if not evidence_type:
            raise ValueError("evidence_type is required")
        if max_records <= 0:
            raise ValueError("max_records must be positive")
        self.database_url = str(database_url)
        self.evidence_type = str(evidence_type)
        self.max_records = int(max_records)
        self._connect_factory = connect_factory
        self._lock = threading.RLock()
        self._conn: Any | None = None
        self.last_error: str | None = None
        self._initialized = False

    @staticmethod
    def _safe(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(k): PostgresEvidenceStore._safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [PostgresEvidenceStore._safe(v) for v in value]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return str(value)

    def _execute(self, conn: Any, operation: str, sql: str, params: Any = ()) -> Any:
        """Run SQL while estimating request bytes sent to the database."""
        sql_bytes = len(str(sql).encode("utf-8"))
        try:
            parameter_bytes = (
                0 if params is None or params == () else len(
                    json.dumps(
                        self._safe(params),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )
            )
        except (TypeError, ValueError):
            parameter_bytes = len(str(params).encode("utf-8"))
        record_postgres_query(
            self.evidence_type,
            operation,
            sql_bytes,
            parameter_bytes,
        )
        return conn.execute(sql, params)

    def _connect(self) -> Any:
        if self._conn is not None and not getattr(self._conn, "closed", False):
            return self._conn
        if self._connect_factory is not None:
            self._conn = self._connect_factory(self.database_url)
            return self._conn
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - exercised by deployment
            raise RuntimeError("psycopg is required for Postgres evidence storage") from exc
        self._conn = psycopg.connect(self.database_url, connect_timeout=5)
        return self._conn

    def _reset_connection(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_schema(self) -> None:
        if self._initialized:
            return
        conn = self._connect()
        self._execute(
            conn,
            "create_table",
            """
            CREATE TABLE IF NOT EXISTS paper_evidence (
                id BIGSERIAL PRIMARY KEY,
                evidence_type TEXT NOT NULL,
                identity_key TEXT NOT NULL,
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                payload JSONB NOT NULL,
                UNIQUE (evidence_type, identity_key)
            )
            """
        )
        self._execute(
            conn,
            "create_index",
            """
            CREATE INDEX IF NOT EXISTS idx_paper_evidence_type_recorded
            ON paper_evidence (evidence_type, recorded_at, id)
            """
        )
        conn.commit()
        self._initialized = True

    def _identity_key(self, record: Mapping[str, Any]) -> str:
        for field in ("capture_id", "position_id", "record_id", "id"):
            value = record.get(field)
            if value:
                return str(value)
        canonical = json.dumps(
            self._safe(record),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _record_read_payloads(self, operation: str, payloads: Iterable[Any]) -> None:
        """Estimate the decoded JSON payload returned by one SELECT operation."""
        safe_rows = [self._safe(row) for row in payloads if isinstance(row, Mapping)]
        payload_bytes = sum(
            len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            for row in safe_rows
        )
        record_postgres_read(
            self.evidence_type,
            operation,
            len(safe_rows),
            payload_bytes,
        )

    def append(self, record: Mapping[str, Any]) -> bool:
        return self.append_many((record,)) == 1

    def upsert(self, record: Mapping[str, Any]) -> bool:
        """Insert or replace one mutable state record by its stable identity.

        Append-only evidence must continue using append(). This method is for
        compact runtime snapshots (for example, one Paper-lab account or
        position-repository snapshot) where retaining every intermediate
        version would waste the free Postgres allowance.
        """
        prepared = self._safe(record)
        with self._lock:
            for attempt in range(2):
                try:
                    conn = self._connect()
                    self._ensure_schema()
                    key = self._identity_key(prepared)
                    payload_json = json.dumps(prepared, ensure_ascii=False, separators=(",", ":"))
                    result = self._execute(
                        conn,
                        "upsert",
                        """
                        INSERT INTO paper_evidence
                            (evidence_type, identity_key, payload)
                        VALUES (%s, %s, %s::jsonb)
                        ON CONFLICT (evidence_type, identity_key)
                        DO UPDATE SET payload = EXCLUDED.payload, recorded_at = NOW()
                        """,
                        (
                            self.evidence_type,
                            key,
                            payload_json,
                        ),
                    )
                    record_postgres_write(self.evidence_type, len(payload_json.encode("utf-8")))
                    conn.commit()
                    self.last_error = None
                    return bool(getattr(result, "rowcount", 0) or 0)
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return False
        return False

    def append_many(self, records: Iterable[Mapping[str, Any]]) -> int:
        prepared = [self._safe(record) for record in records]
        if not prepared:
            return 0
        with self._lock:
            for attempt in range(2):
                try:
                    conn = self._connect()
                    self._ensure_schema()
                    inserted = 0
                    for record in prepared:
                        key = self._identity_key(record)
                        payload_json = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                        result = self._execute(
                            conn,
                            "append",
                            """
                            INSERT INTO paper_evidence
                                (evidence_type, identity_key, payload)
                            VALUES (%s, %s, %s::jsonb)
                            ON CONFLICT (evidence_type, identity_key) DO NOTHING
                            """,
                            (
                                self.evidence_type,
                                key,
                                payload_json,
                            ),
                        )
                        record_postgres_write(self.evidence_type, len(payload_json.encode("utf-8")))
                        inserted += int(getattr(result, "rowcount", 0) or 0)
                    conn.commit()
                    self.last_error = None
                    self._compact_if_needed(conn)
                    return inserted
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return 0
        return 0

    def _compact_if_needed(self, conn: Any) -> None:
        # Evidence volume in this experiment is expected to remain well below
        # the bound. Keep the retention rule explicit without deleting history
        # during normal operation unless the configured ceiling is exceeded.
        row = self._execute(
            conn,
            "retention_count",
            "SELECT COUNT(*) FROM paper_evidence WHERE evidence_type = %s",
            (self.evidence_type,),
        ).fetchone()
        count = int(row[0]) if row else 0
        record_postgres_read(
            self.evidence_type,
            "retention_count",
            0,
            len(str(count).encode("utf-8")),
        )
        if count <= self.max_records:
            return
        delete_count = count - self.max_records
        self._execute(
            conn,
            "retention_delete",
            """
            DELETE FROM paper_evidence
            WHERE id IN (
                SELECT id
                FROM paper_evidence
                WHERE evidence_type = %s
                ORDER BY recorded_at ASC, id ASC
                LIMIT %s
            )
            """,
            (self.evidence_type, delete_count),
        )
        conn.commit()

    def get_by_identity(self, identity_key: str) -> dict[str, Any] | None:
        """Fetch one evidence record by its stable identity without loading its history."""
        key = str(identity_key or "").strip()
        if not key:
            return None
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    row = self._execute(
                        self._connect(),
                        "get_by_identity",
                        """
                        SELECT payload
                        FROM paper_evidence
                        WHERE evidence_type = %s AND identity_key = %s
                        LIMIT 1
                        """,
                        (self.evidence_type, key),
                    ).fetchone()
                    self._record_read_payloads(
                        "get_by_identity",
                        [row[0]] if row and isinstance(row[0], Mapping) else [],
                    )
                    self.last_error = None
                    if not row or not isinstance(row[0], Mapping):
                        return None
                    return dict(row[0])
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return None
        return None

    def existing_identity_keys(self, identity_keys: Iterable[str]) -> set[str]:
        """Return which stable identities already exist without fetching JSON payloads."""
        keys = list(dict.fromkeys(
            str(value).strip() for value in identity_keys if str(value).strip()
        ))
        if not keys:
            self.last_error = None
            return set()
        found: set[str] = set()
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    conn = self._connect()
                    for offset in range(0, len(keys), 500):
                        batch = keys[offset:offset + 500]
                        rows = self._execute(
                            conn,
                            "existing_identity_keys",
                            """
                            SELECT identity_key
                            FROM paper_evidence
                            WHERE evidence_type = %s
                              AND identity_key = ANY(%s::text[])
                            """,
                            (self.evidence_type, batch),
                        ).fetchall()
                        existing = [
                            str(row[0]) for row in rows
                            if row and row[0] is not None
                        ]
                        found.update(existing)
                        record_postgres_read(
                            self.evidence_type,
                            "existing_identity_keys",
                            len(existing),
                            sum(len(value.encode("utf-8")) for value in existing),
                        )
                    self.last_error = None
                    return found
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    found = set()
                    if attempt == 1:
                        return set()
        return set()

    def read_by_identity_keys(self, identity_keys: Iterable[str]) -> list[dict[str, Any]]:
        """Fetch only selected evidence identities without materializing the store."""
        keys = list(dict.fromkeys(str(value).strip() for value in identity_keys if str(value).strip()))
        if not keys:
            self.last_error = None
            return []
        rows_out: list[dict[str, Any]] = []
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    conn = self._connect()
                    for offset in range(0, len(keys), 500):
                        batch = keys[offset:offset + 500]
                        rows = self._execute(
                            conn,
                            "read_by_identity_keys",
                            """
                            SELECT payload
                            FROM paper_evidence
                            WHERE evidence_type = %s
                              AND identity_key = ANY(%s::text[])
                            """,
                            (self.evidence_type, batch),
                        ).fetchall()
                        batch_records = [
                            dict(row[0]) for row in rows
                            if row and isinstance(row[0], Mapping)
                        ]
                        rows_out.extend(batch_records)
                        self._record_read_payloads("read_by_identity_keys", batch_records)
                    self.last_error = None
                    return rows_out
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    rows_out = []
                    if attempt == 1:
                        return []
        return []

    def read_by_payload_values(
        self,
        payload_field: str,
        values: Iterable[str],
    ) -> list[dict[str, Any]]:
        """Fetch only rows whose JSON payload field matches a bounded value set."""
        field = str(payload_field or "").strip()
        keys = list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
        if not field or not keys:
            self.last_error = None
            return []
        rows_out: list[dict[str, Any]] = []
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    conn = self._connect()
                    for offset in range(0, len(keys), 500):
                        batch = keys[offset:offset + 500]
                        rows = self._execute(
                            conn,
                            "read_by_payload_values",
                            """
                            SELECT payload
                            FROM paper_evidence
                            WHERE evidence_type = %s
                              AND payload ->> %s = ANY(%s::text[])
                            """,
                            (self.evidence_type, field, batch),
                        ).fetchall()
                        batch_records = [
                            dict(row[0]) for row in rows
                            if row and isinstance(row[0], Mapping)
                        ]
                        rows_out.extend(batch_records)
                        self._record_read_payloads("read_by_payload_values", batch_records)
                    self.last_error = None
                    return rows_out
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    rows_out = []
                    if attempt == 1:
                        return []
        return []

    def read_all(self) -> list[dict[str, Any]]:
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    rows = self._execute(
                        self._connect(),
                        "read_all",
                        """
                        SELECT payload
                        FROM paper_evidence
                        WHERE evidence_type = %s
                        ORDER BY id ASC
                        """,
                        (self.evidence_type,),
                    ).fetchall()
                    records = [dict(row[0]) for row in rows if isinstance(row[0], Mapping)]
                    self._record_read_payloads("read_all", records)
                    self.last_error = None
                    return records
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return []
        return []

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        records = self.read_all()
        return records[-int(limit):]

    def read_time_range(
        self,
        timestamp_field: str,
        start_utc: str,
        end_utc: str,
    ) -> list[dict[str, Any]]:
        """Read only JSON records whose timestamp field falls in a UTC range."""
        field = str(timestamp_field or "").strip()
        if not field:
            return []
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    rows = self._execute(
                        self._connect(),
                        "read_time_range",
                        """
                        SELECT payload
                        FROM paper_evidence
                        WHERE evidence_type = %s
                          AND payload ? %s
                          AND ((payload ->> %s)::timestamptz) >= %s::timestamptz
                          AND ((payload ->> %s)::timestamptz) < %s::timestamptz
                        ORDER BY id ASC
                        """,
                        (
                            self.evidence_type,
                            field,
                            field,
                            str(start_utc),
                            field,
                            str(end_utc),
                        ),
                    ).fetchall()
                    records = [dict(row[0]) for row in rows if isinstance(row[0], Mapping)]
                    self._record_read_payloads("read_time_range", records)
                    self.last_error = None
                    return records
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return []
        return []
    def count(self) -> int:
        """Return the record count without loading JSON payloads into memory."""
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    row = self._execute(
                        self._connect(),
                        "count",
                        "SELECT COUNT(*) FROM paper_evidence WHERE evidence_type = %s",
                        (self.evidence_type,),
                    ).fetchone()
                    count = int(row[0]) if row else 0
                    record_postgres_read(
                        self.evidence_type,
                        "count",
                        0,
                        len(str(count).encode("utf-8")),
                    )
                    self.last_error = None
                    return count
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return 0
        return 0

    def summary(self) -> dict[str, Any]:
        return {
            "backend": "postgres",
            "schema_version": self.SCHEMA_VERSION,
            "evidence_type": self.evidence_type,
            "record_count": self.count(),
            "last_error": self.last_error,
        }

    def close(self) -> None:
        with self._lock:
            self._reset_connection()
            self._initialized = False


def database_url_from_env() -> str | None:
    value = os.getenv("PAPER_EVIDENCE_DATABASE_URL") or os.getenv("DATABASE_URL")
    value = str(value or "").strip()
    return value or None


__all__ = ["PostgresEvidenceStore", "database_url_from_env"]
