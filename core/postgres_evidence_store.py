"""Optional durable Postgres store for Paper/Shadow evidence.

The store is diagnostic-only. It is compatible with the append/read interface
used by the existing JSONL evidence stores, so enabling it does not change
strategy, risk, Trade Manager, or execution authority.

The database URL is supplied by the runtime environment and is never persisted
in the repository or returned by diagnostics.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import os
import re
import threading
from typing import Any, Callable, Iterable, Mapping

from .render_egress_metrics import record_postgres_query, record_postgres_read, record_postgres_write


_DATABASE_URL_CREDENTIALS_RE = re.compile(
    r"(?i)\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/@\s]+@[^\s\"'<>]+"
)
_DATABASE_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|sslpassword|user|username)\s*=\s*(?:'[^']*'|\"[^\"]*\"|[^\s,;]+)"
)


def safe_database_error(error: BaseException | str) -> str:
    """Return a bounded database error without leaking credentials or DSNs."""
    if isinstance(error, BaseException):
        message = f"{type(error).__name__}: {error}"
    else:
        message = str(error or "Database operation failed")
    message = _DATABASE_URL_CREDENTIALS_RE.sub("[REDACTED_DATABASE_URL]", message)
    message = _DATABASE_SECRET_KV_RE.sub(
        lambda match: f"{match.group(1)}=[REDACTED]",
        message,
    )
    return message[:600]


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
        compress_fields: Iterable[str] = (),
        retention_check_interval: int = 64,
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
        self.compress_fields = tuple(
            dict.fromkeys(str(field).strip() for field in compress_fields if str(field).strip())
        )
        self.retention_check_interval = max(1, int(retention_check_interval))
        self._writes_since_retention_check = 0
        self._retention_check_due = True
        # Hot-path diagnostics may read a cheap instance-local count. Explicit
        # count() remains authoritative; retention checks periodically refresh
        # this cache from Postgres.
        self._record_count_cache: int | None = None
        self._record_count_cache_attempted = False
        self._lock = threading.RLock()
        self._conn: Any | None = None
        self.last_error: str | None = None
        self._initialized = False

    @staticmethod
    def _validate_finite_json(value: Any, path: str = "$") -> None:
        """Reject NaN/Infinity before data reaches JSONB or identity hashing."""
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"{path} contains a non-finite number")
            return
        if isinstance(value, Mapping):
            for key, item in value.items():
                PostgresEvidenceStore._validate_finite_json(item, f"{path}.{key}")
            return
        if isinstance(value, (list, tuple, set)):
            for index, item in enumerate(value):
                PostgresEvidenceStore._validate_finite_json(item, f"{path}[{index}]")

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
                        allow_nan=False,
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
            allow_nan=False,
        )
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _record_read_payloads(self, operation: str, payloads: Iterable[Any]) -> None:
        """Estimate the decoded JSON payload returned by one SELECT operation."""
        safe_rows = [self._safe(row) for row in payloads if isinstance(row, Mapping)]
        payload_bytes = sum(
            len(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
            for row in safe_rows
        )
        record_postgres_read(
            self.evidence_type,
            operation,
            len(safe_rows),
            payload_bytes,
        )

    def _compress_storage_record(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Compress selected large JSON fields, keeping identity/query metadata readable."""
        prepared = self._safe(record)
        if not self.compress_fields:
            return prepared

        compressed: dict[str, str] = {}
        for field in self.compress_fields:
            if field not in prepared:
                continue
            value = prepared.pop(field)
            raw = json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            if len(raw) < 256:
                prepared[field] = value
                continue
            packed = gzip.compress(raw, compresslevel=6, mtime=0)
            compressed[field] = base64.b64encode(packed).decode("ascii")

        if compressed:
            prepared["__paper_evidence_compressed_fields_v1"] = compressed
        return prepared

    @staticmethod
    def _restore_storage_record(record: Mapping[str, Any]) -> dict[str, Any]:
        """Restore compressed fields while remaining compatible with old uncompressed rows."""
        restored = dict(record)
        compressed = restored.pop("__paper_evidence_compressed_fields_v1", None)
        if compressed is None:
            return restored
        if not isinstance(compressed, Mapping):
            raise ValueError("compressed evidence field marker must be an object")
        for field, encoded in compressed.items():
            if not isinstance(field, str) or not isinstance(encoded, str):
                raise ValueError("compressed evidence field entry is invalid")
            if field in restored:
                raise ValueError(f"compressed evidence field conflicts with stored field: {field}")
            try:
                raw = gzip.decompress(base64.b64decode(encoded, validate=True))
                restored_value = json.loads(raw.decode("utf-8"))
                PostgresEvidenceStore._validate_finite_json(restored_value, f"compressed.{field}")
                restored[field] = restored_value
            except Exception as exc:
                raise ValueError(
                    f"unable to restore compressed evidence field {field}: {type(exc).__name__}"
                ) from exc
        return restored

    def _decode_rows(self, rows: Iterable[Any]) -> list[dict[str, Any]]:
        return [
            self._restore_storage_record(dict(row))
            for row in rows
            if isinstance(row, Mapping)
        ]

    def _maybe_compact_after_append(self, conn: Any, inserted: int) -> None:
        """Amortize retention count queries without changing the configured record cap."""
        self._writes_since_retention_check += max(0, int(inserted))
        if (
            not self._retention_check_due
            and self._writes_since_retention_check < self.retention_check_interval
        ):
            return
        self._compact_if_needed(conn)
        self._retention_check_due = False
        self._writes_since_retention_check = 0

    def append(self, record: Mapping[str, Any]) -> bool:
        return self.append_many((record,)) == 1

    def upsert(self, record: Mapping[str, Any]) -> bool:
        """Insert or replace one mutable state record by its stable identity."""
        return self.upsert_many((record,)) == 1

    def upsert_many(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        batch_size: int = 100,
    ) -> int:
        """Insert or replace many mutable records with bounded multi-row SQL.

        Append-only evidence must continue using append()/append_many(). This
        method is for mutable runtime snapshots and checkpoints. Duplicate
        identities within one input batch are collapsed to the last supplied
        payload, matching sequential upsert semantics while avoiding
        PostgreSQL's "cannot affect row a second time" conflict error.
        """
        try:
            prepared_by_key: dict[str, dict[str, Any]] = {}
            for index, record in enumerate(records):
                prepared = self._safe(record)
                if not isinstance(prepared, Mapping):
                    raise ValueError(f"evidence record {index} must be a JSON object")
                self._validate_finite_json(prepared, f"$[{index}]")
                json.dumps(prepared, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                prepared_by_key[self._identity_key(prepared)] = dict(prepared)
            if not prepared_by_key:
                self.last_error = None
                return 0
            chunk_size = max(1, min(500, int(batch_size)))
            prepared_rows = []
            for key, record in prepared_by_key.items():
                stored_record = self._compress_storage_record(record)
                payload_json = json.dumps(
                    stored_record,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                prepared_rows.append((key, payload_json))
        except (TypeError, ValueError, OverflowError) as exc:
            self.last_error = safe_database_error(exc)
            return 0

        with self._lock:
            for attempt in range(2):
                try:
                    conn = self._connect()
                    self._ensure_schema()
                    affected = 0
                    for offset in range(0, len(prepared_rows), chunk_size):
                        batch = prepared_rows[offset:offset + chunk_size]
                        values_sql = ", ".join(
                            ["(%s, %s, %s::jsonb)"] * len(batch)
                        )
                        params = tuple(
                            value
                            for key, payload_json in batch
                            for value in (self.evidence_type, key, payload_json)
                        )
                        result = self._execute(
                            conn,
                            "upsert_many",
                            f"""
                            INSERT INTO paper_evidence
                                (evidence_type, identity_key, payload)
                            VALUES {values_sql}
                            ON CONFLICT (evidence_type, identity_key)
                            DO UPDATE SET payload = EXCLUDED.payload, recorded_at = NOW()
                            """,
                            params,
                        )
                        affected += int(getattr(result, "rowcount", 0) or 0)
                    conn.commit()
                    for _key, payload_json in prepared_rows:
                        record_postgres_write(
                            self.evidence_type,
                            len(payload_json.encode("utf-8")),
                        )
                    # A multi-row upsert can insert new identities or update
                    # existing ones; rowcount cannot distinguish those cases.
                    self._record_count_cache = None
                    self._record_count_cache_attempted = False
                    self.last_error = None
                    return affected
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
                    self._record_count_cache = None
                    self._record_count_cache_attempted = True
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return 0
        return 0

    def append_many(self, records: Iterable[Mapping[str, Any]]) -> int:
        try:
            prepared = [self._safe(record) for record in records]
            if not prepared:
                return 0
            for index, record in enumerate(prepared):
                if not isinstance(record, Mapping):
                    raise ValueError(f"evidence record {index} must be a JSON object")
                self._validate_finite_json(record, f"$[{index}]")
                json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError, OverflowError) as exc:
            self.last_error = safe_database_error(exc)
            return 0
        with self._lock:
            for attempt in range(2):
                try:
                    conn = self._connect()
                    self._ensure_schema()
                    inserted = 0
                    for record in prepared:
                        key = self._identity_key(record)
                        stored_record = self._compress_storage_record(record)
                        payload_json = json.dumps(stored_record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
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
                    if self._record_count_cache is not None:
                        self._record_count_cache += inserted
                    self.last_error = None
                    self._maybe_compact_after_append(conn, inserted)
                    return inserted
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
                    self._record_count_cache = None
                    self._record_count_cache_attempted = True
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
        # SELECT opens a psycopg transaction too. Close it even when the
        # retention cap is not exceeded so Neon can scale idle compute to zero.
        conn.commit()
        count = int(row[0]) if row else 0
        self._record_count_cache = count
        self._record_count_cache_attempted = True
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
        self._record_count_cache = max(0, count - delete_count)
        self._record_count_cache_attempted = True

    def get_by_identity(self, identity_key: str) -> dict[str, Any] | None:
        """Fetch one evidence record by its stable identity without loading its history."""
        key = str(identity_key or "").strip()
        if not key:
            return None
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    conn = self._connect()
                    row = self._execute(
                        conn,
                        "get_by_identity",
                        """
                        SELECT payload
                        FROM paper_evidence
                        WHERE evidence_type = %s AND identity_key = %s
                        LIMIT 1
                        """,
                        (self.evidence_type, key),
                    ).fetchone()
                    conn.commit()
                    self._record_read_payloads(
                        "get_by_identity",
                        [row[0]] if row and isinstance(row[0], Mapping) else [],
                    )
                    self.last_error = None
                    if not row or not isinstance(row[0], Mapping):
                        return None
                    return self._restore_storage_record(dict(row[0]))
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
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
                    conn.commit()
                    self.last_error = None
                    return found
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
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
                        raw_records = [
                            dict(row[0]) for row in rows
                            if row and isinstance(row[0], Mapping)
                        ]
                        self._record_read_payloads("read_by_identity_keys", raw_records)
                        rows_out.extend(self._decode_rows(raw_records))
                    conn.commit()
                    self.last_error = None
                    return rows_out
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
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
                        raw_records = [
                            dict(row[0]) for row in rows
                            if row and isinstance(row[0], Mapping)
                        ]
                        self._record_read_payloads("read_by_payload_values", raw_records)
                        rows_out.extend(self._decode_rows(raw_records))
                    conn.commit()
                    self.last_error = None
                    return rows_out
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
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
                    conn = self._connect()
                    rows = self._execute(
                        conn,
                        "read_all",
                        """
                        SELECT payload
                        FROM paper_evidence
                        WHERE evidence_type = %s
                        ORDER BY id ASC
                        """,
                        (self.evidence_type,),
                    ).fetchall()
                    conn.commit()
                    raw_records = [dict(row[0]) for row in rows if isinstance(row[0], Mapping)]
                    self._record_read_payloads("read_all", raw_records)
                    records = self._decode_rows(raw_records)
                    self.last_error = None
                    return records
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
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
                    conn = self._connect()
                    rows = self._execute(
                        conn,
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
                    conn.commit()
                    raw_records = [dict(row[0]) for row in rows if isinstance(row[0], Mapping)]
                    self._record_read_payloads("read_time_range", raw_records)
                    records = self._decode_rows(raw_records)
                    self.last_error = None
                    return records
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return []
        return []

    def aggregate_outcomes_window(self, days: int = 7) -> dict[str, Any] | None:
        """Return compact Paper outcome aggregates without transferring raw evidence rows.

        PostgreSQL filters the indexed evidence window and returns only one total
        plus bounded categorical rollups. Large compressed evidence fields and
        frozen candle captures never leave the database for this operation.
        """
        if isinstance(days, bool):
            raise ValueError("days must be an integer between 1 and 90")
        try:
            window_days = int(days)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("days must be an integer between 1 and 90") from exc
        if window_days != days or not 1 <= window_days <= 90:
            raise ValueError("days must be an integer between 1 and 90")

        sql = """
            WITH scoped AS (
                SELECT
                    COALESCE(NULLIF(BTRIM(payload->>'trade_mode'), ''), 'UNKNOWN') AS trade_mode,
                    COALESCE(NULLIF(BTRIM(payload->>'close_reason'), ''), 'UNKNOWN') AS close_reason,
                    CASE
                        WHEN jsonb_typeof(payload->'realized_pnl') = 'number'
                        THEN (payload->>'realized_pnl')::numeric
                    END AS realized_pnl,
                    CASE
                        WHEN jsonb_typeof(payload->'gross_pnl') = 'number'
                        THEN (payload->>'gross_pnl')::numeric
                    END AS gross_pnl,
                    CASE
                        WHEN jsonb_typeof(payload->'fees') = 'number'
                        THEN (payload->>'fees')::numeric
                    END AS fees
                FROM paper_evidence
                WHERE evidence_type = %s
                  AND recorded_at >= NOW() - (%s * INTERVAL '1 day')
            ),
            rollups AS (
                SELECT
                    CASE
                        WHEN GROUPING(trade_mode) = 1 AND GROUPING(close_reason) = 1
                            THEN 'TOTAL'
                        WHEN GROUPING(close_reason) = 1
                            THEN 'TRADE_MODE'
                        WHEN GROUPING(trade_mode) = 1
                            THEN 'CLOSE_REASON'
                        ELSE 'TRADE_MODE_CLOSE_REASON'
                    END AS group_type,
                    CASE
                        WHEN GROUPING(trade_mode) = 1 AND GROUPING(close_reason) = 1
                            THEN 'ALL'
                        WHEN GROUPING(close_reason) = 1
                            THEN trade_mode
                        WHEN GROUPING(trade_mode) = 1
                            THEN close_reason
                        ELSE trade_mode
                    END AS group_key,
                    CASE
                        WHEN GROUPING(trade_mode) = 0 AND GROUPING(close_reason) = 0
                            THEN close_reason
                        ELSE NULL
                    END AS group_subkey,
                    COUNT(*)::bigint AS records,
                    COUNT(realized_pnl)::bigint AS pnl_records,
                    COUNT(*) FILTER (WHERE realized_pnl > 0)::bigint AS wins,
                    COUNT(*) FILTER (WHERE realized_pnl < 0)::bigint AS losses,
                    COUNT(*) FILTER (WHERE realized_pnl = 0)::bigint AS flats,
                    SUM(gross_pnl)::text AS gross_pnl,
                    SUM(fees)::text AS fees,
                    SUM(realized_pnl)::text AS net_pnl,
                    COALESCE(SUM(realized_pnl) FILTER (WHERE realized_pnl > 0), 0)::text
                        AS positive_net_pnl,
                    COALESCE(SUM(realized_pnl) FILTER (WHERE realized_pnl < 0), 0)::text
                        AS negative_net_pnl
                FROM scoped
                GROUP BY GROUPING SETS ((), (trade_mode), (close_reason), (trade_mode, close_reason))
            )
            SELECT group_type, group_key, group_subkey, records, pnl_records, wins, losses, flats,
                   gross_pnl, fees, net_pnl, positive_net_pnl, negative_net_pnl
            FROM rollups
            ORDER BY
                CASE group_type
                    WHEN 'TOTAL' THEN 0
                    WHEN 'TRADE_MODE' THEN 1
                    ELSE 2
                END,
                records DESC,
                group_key
            LIMIT 50
        """

        def as_float(value: Any) -> float | None:
            if value is None:
                return None
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                return None
            return number if math.isfinite(number) else None

        def summarize(row: Any) -> dict[str, Any]:
            records = int(row[2] or 0)
            pnl_records = int(row[3] or 0)
            wins = int(row[4] or 0)
            losses = int(row[5] or 0)
            flats = int(row[6] or 0)
            gross_pnl = as_float(row[7])
            fees = as_float(row[8])
            net_pnl = as_float(row[9])
            positive_net = as_float(row[10]) or 0.0
            negative_net = as_float(row[11]) or 0.0
            decisive = wins + losses
            return {
                "records": records,
                "pnl_records": pnl_records,
                "records_missing_net_pnl": max(0, records - pnl_records),
                "wins": wins,
                "losses": losses,
                "flat": flats,
                "win_rate_percent": round(wins / decisive * 100.0, 2) if decisive else None,
                "gross_pnl": round(gross_pnl, 6) if gross_pnl is not None else None,
                "fees": round(fees, 6) if fees is not None else None,
                "net_pnl": round(net_pnl, 6) if net_pnl is not None and pnl_records else None,
                "avg_net_pnl_per_trade": (
                    round(net_pnl / pnl_records, 6)
                    if net_pnl is not None and pnl_records else None
                ),
                "profit_factor": (
                    round(positive_net / abs(negative_net), 4)
                    if negative_net < 0 else None
                ),
            }

        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    conn = self._connect()
                    rows = self._execute(
                        conn,
                        "aggregate_outcomes_window",
                        sql,
                        (self.evidence_type, window_days),
                    ).fetchall()
                    conn.commit()

                    total = None
                    by_trade_mode: dict[str, dict[str, Any]] = {}
                    by_close_reason: dict[str, dict[str, Any]] = {}
                    by_trade_mode_and_close_reason: dict[str, dict[str, dict[str, Any]]] = {}
                    compact_rows = []
                    for row in rows:
                        if not row or len(row) < 13:
                            continue
                        group_type = str(row[0] or "").upper()
                        group_key = str(row[1] or "UNKNOWN")
                        group_subkey = str(row[2] or "UNKNOWN") if row[2] is not None else None
                        summary = summarize((row[0], row[1], *row[3:]))
                        compact_rows.append([
                            group_type,
                            group_key,
                            group_subkey,
                            *[str(value) if value is not None else None for value in row[3:]],
                        ])
                        if group_type == "TOTAL":
                            total = summary
                        elif group_type == "TRADE_MODE":
                            by_trade_mode[group_key] = summary
                        elif group_type == "CLOSE_REASON":
                            by_close_reason[group_key] = summary
                        elif group_type == "TRADE_MODE_CLOSE_REASON" and group_subkey is not None:
                            by_trade_mode_and_close_reason.setdefault(group_key, {})[group_subkey] = summary

                    if total is None:
                        raise RuntimeError("PAPER_OUTCOME_AGGREGATE_TOTAL_MISSING")
                    payload_bytes = len(
                        json.dumps(
                            compact_rows,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    )
                    record_postgres_read(
                        self.evidence_type,
                        "aggregate_outcomes_window",
                        len(compact_rows),
                        payload_bytes,
                    )
                    self.last_error = None
                    return {
                        "window_days": window_days,
                        "window_basis": "paper_evidence.recorded_at",
                        "total": total,
                        "by_trade_mode": by_trade_mode,
                        "by_close_reason": by_close_reason,
                        "by_trade_mode_and_close_reason": by_trade_mode_and_close_reason,
                    }
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        return None
        return None

    def cached_count(self) -> int:
        """Return an instance-local count for hot-path diagnostics.

        The first read is loaded from Postgres. Successful appends update the
        cache, and retention checks refresh it periodically. Call count() when
        an authoritative database count is required.
        """
        with self._lock:
            if self._record_count_cache is not None:
                return self._record_count_cache
            if self._record_count_cache_attempted:
                # Do not retry a failed bootstrap query on every market cycle.
                # Explicit count() remains available to retry and refresh it.
                return 0
            return self.count()

    def count(self) -> int:
        """Return the authoritative record count without loading JSON payloads."""
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    conn = self._connect()
                    row = self._execute(
                        conn,
                        "count",
                        "SELECT COUNT(*) FROM paper_evidence WHERE evidence_type = %s",
                        (self.evidence_type,),
                    ).fetchone()
                    conn.commit()
                    count = int(row[0]) if row else 0
                    self._record_count_cache = count
                    self._record_count_cache_attempted = True
                    record_postgres_read(
                        self.evidence_type,
                        "count",
                        0,
                        len(str(count).encode("utf-8")),
                    )
                    self.last_error = None
                    return count
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
                    self._record_count_cache = None
                    self._record_count_cache_attempted = True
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


__all__ = ["PostgresEvidenceStore", "database_url_from_env", "safe_database_error"]
