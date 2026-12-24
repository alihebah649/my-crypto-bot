"""Bounded process-local estimates of application-originated Render egress.

This is diagnostic instrumentation only. It stores aggregate counts and payload
sizes, never request bodies, credentials, raw URLs, or client IP addresses.
The estimates exclude TLS/TCP framing and database protocol overhead.
"""
from __future__ import annotations

import ipaddress
import json
import threading
from collections import Counter
from typing import Any, Mapping
from urllib.parse import urlencode, urlparse


_LOCK = threading.RLock()
_HTTP_REQUEST_CALLS = 0
_HTTP_REQUEST_BYTES = 0
_HTTP_REQUEST_BY_HOST: Counter[str] = Counter()
_HTTP_REQUEST_BY_HOST_PATH: Counter[str] = Counter()
_HTTP_REQUEST_UNKNOWN_BODY = 0

_POSTGRES_WRITE_RECORDS = 0
_POSTGRES_WRITE_BYTES = 0
_POSTGRES_WRITE_BY_TYPE: Counter[str] = Counter()
_POSTGRES_WRITE_RECORDS_BY_TYPE: Counter[str] = Counter()

_POSTGRES_READ_QUERIES = 0
_POSTGRES_READ_ROWS = 0
_POSTGRES_READ_BYTES = 0
_POSTGRES_READ_QUERIES_BY_TYPE: Counter[str] = Counter()
_POSTGRES_READ_ROWS_BY_TYPE: Counter[str] = Counter()
_POSTGRES_READ_BYTES_BY_TYPE: Counter[str] = Counter()
_POSTGRES_READ_QUERIES_BY_OPERATION: Counter[str] = Counter()

_POSTGRES_QUERY_COUNT = 0
_POSTGRES_QUERY_REQUEST_BYTES = 0
_POSTGRES_QUERY_SQL_BYTES = 0
_POSTGRES_QUERY_PARAMETER_BYTES = 0
_POSTGRES_QUERY_COUNT_BY_TYPE: Counter[str] = Counter()
_POSTGRES_QUERY_BYTES_BY_TYPE: Counter[str] = Counter()
_POSTGRES_QUERY_COUNT_BY_OPERATION: Counter[str] = Counter()

_HTTP_RESPONSE_COUNT = 0
_HTTP_RESPONSE_BYTES = 0
_HTTP_RESPONSE_UNKNOWN_SIZE = 0
_HTTP_RESPONSE_BY_ROUTE: Counter[str] = Counter()
_HTTP_RESPONSE_COUNT_BY_ROUTE: Counter[str] = Counter()
_HTTP_RESPONSE_BY_CLIENT_SCOPE: Counter[str] = Counter()
_HTTP_RESPONSE_COUNT_BY_CLIENT_SCOPE: Counter[str] = Counter()


def _bounded_key(value: str, *, max_length: int = 120) -> str:
    text = str(value or "UNKNOWN")
    return text[:max_length]


def _bump(counter: Counter[str], key: str, amount: int) -> None:
    normalized = _bounded_key(key)
    # Leave headroom for independently namespaced hosted Paper venue evidence
    # types while keeping the process-local telemetry cardinality bounded.
    if normalized not in counter and len(counter) >= 80:
        normalized = "OTHER"
    counter[normalized] += int(amount)


def _external_host(host: str) -> bool:
    normalized = str(host or "").strip(".").lower()
    if not normalized or normalized in {"localhost", "localhost.localdomain"}:
        return False
    if normalized.endswith((".internal", ".local")):
        return False
    try:
        return not ipaddress.ip_address(normalized).is_private
    except ValueError:
        return True


def _safe_request_path(parsed: Any) -> str:
    path = str(getattr(parsed, "path", "") or "/")
    host = str(getattr(parsed, "hostname", "") or "").lower()
    # Telegram bot tokens are embedded in the URL path.
    if host == "api.telegram.org":
        pieces = path.split("/")
        if len(pieces) > 1 and pieces[1].startswith("bot"):
            pieces[1] = "bot<redacted>"
            path = "/".join(pieces)
    return _bounded_key(path, max_length=160)


def _body_size(data: Any, json_payload: Any) -> tuple[int, bool]:
    if json_payload is not None:
        try:
            return len(json.dumps(json_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), False
        except (TypeError, ValueError):
            return 0, True
    if data is None:
        return 0, False
    if isinstance(data, bytes):
        return len(data), False
    if isinstance(data, str):
        return len(data.encode("utf-8")), False
    if isinstance(data, Mapping):
        try:
            return len(urlencode(data, doseq=True).encode("utf-8")), False
        except (TypeError, ValueError):
            return 0, True
    return 0, True


def record_http_request(
    *,
    method: str,
    url: str,
    params: Any = None,
    headers: Mapping[str, Any] | None = None,
    data: Any = None,
    json_payload: Any = None,
) -> None:
    """Estimate payload bytes attempted in one real external HTTP request."""
    global _HTTP_REQUEST_CALLS, _HTTP_REQUEST_BYTES, _HTTP_REQUEST_UNKNOWN_BODY
    parsed = urlparse(str(url or ""))
    host = str(parsed.hostname or "UNKNOWN").lower()
    if not _external_host(host):
        return

    query_bytes = 0
    if params:
        try:
            query_bytes = len(urlencode(params, doseq=True).encode("utf-8"))
        except (TypeError, ValueError):
            query_bytes = 0
    body_bytes, unknown_body = _body_size(data, json_payload)
    header_bytes = 0
    for key, value in (headers or {}).items():
        header_bytes += len(str(key).encode("utf-8")) + len(str(value).encode("utf-8")) + 4
    path = _safe_request_path(parsed)
    method_bytes = len(str(method or "GET").upper().encode("ascii", errors="ignore"))
    url_bytes = len((parsed.netloc + parsed.path).encode("utf-8")) + query_bytes
    estimated_bytes = method_bytes + url_bytes + header_bytes + body_bytes
    host_path = f"{host}{path}"

    with _LOCK:
        _HTTP_REQUEST_CALLS += 1
        _HTTP_REQUEST_BYTES += estimated_bytes
        _bump(_HTTP_REQUEST_BY_HOST, host, estimated_bytes)
        _bump(_HTTP_REQUEST_BY_HOST_PATH, host_path, estimated_bytes)
        if unknown_body:
            _HTTP_REQUEST_UNKNOWN_BODY += 1


def record_postgres_write(evidence_type: str, payload_bytes: int) -> None:
    """Record JSON payload bytes sent in an INSERT/UPSERT to the evidence DB."""
    global _POSTGRES_WRITE_RECORDS, _POSTGRES_WRITE_BYTES
    key = _bounded_key(evidence_type, max_length=100)
    size = max(0, int(payload_bytes))
    with _LOCK:
        _POSTGRES_WRITE_RECORDS += 1
        _POSTGRES_WRITE_BYTES += size
        _bump(_POSTGRES_WRITE_BY_TYPE, key, size)
        _bump(_POSTGRES_WRITE_RECORDS_BY_TYPE, key, 1)


def record_postgres_query(
    evidence_type: str,
    operation: str,
    sql_bytes: int,
    parameter_bytes: int,
) -> None:
    """Estimate one PostgreSQL request sent from the app to its database."""
    global _POSTGRES_QUERY_COUNT, _POSTGRES_QUERY_REQUEST_BYTES
    global _POSTGRES_QUERY_SQL_BYTES, _POSTGRES_QUERY_PARAMETER_BYTES
    type_key = _bounded_key(evidence_type, max_length=100)
    operation_key = _bounded_key(operation, max_length=60)
    sql_size = max(0, int(sql_bytes))
    parameter_size = max(0, int(parameter_bytes))
    request_size = sql_size + parameter_size
    with _LOCK:
        _POSTGRES_QUERY_COUNT += 1
        _POSTGRES_QUERY_REQUEST_BYTES += request_size
        _POSTGRES_QUERY_SQL_BYTES += sql_size
        _POSTGRES_QUERY_PARAMETER_BYTES += parameter_size
        _bump(_POSTGRES_QUERY_COUNT_BY_TYPE, type_key, 1)
        _bump(_POSTGRES_QUERY_BYTES_BY_TYPE, type_key, request_size)
        _bump(_POSTGRES_QUERY_COUNT_BY_OPERATION, f"{type_key}:{operation_key}", 1)


def record_postgres_read(
    evidence_type: str,
    operation: str,
    row_count: int,
    payload_bytes: int,
) -> None:
    """Record JSON payload bytes returned by one successful evidence SELECT.

    These are decoded JSON payload estimates, not wire-byte measurements; they
    intentionally exclude PostgreSQL protocol and TLS/TCP framing overhead.
    """
    global _POSTGRES_READ_QUERIES, _POSTGRES_READ_ROWS, _POSTGRES_READ_BYTES
    type_key = _bounded_key(evidence_type, max_length=100)
    operation_key = _bounded_key(operation, max_length=60)
    size = max(0, int(payload_bytes))
    rows = max(0, int(row_count))
    with _LOCK:
        _POSTGRES_READ_QUERIES += 1
        _POSTGRES_READ_ROWS += rows
        _POSTGRES_READ_BYTES += size
        _bump(_POSTGRES_READ_QUERIES_BY_TYPE, type_key, 1)
        _bump(_POSTGRES_READ_ROWS_BY_TYPE, type_key, rows)
        _bump(_POSTGRES_READ_BYTES_BY_TYPE, type_key, size)
        _bump(_POSTGRES_READ_QUERIES_BY_OPERATION, f"{type_key}:{operation_key}", 1)


def _client_scope(address: str | None) -> str:
    if not address:
        return "UNKNOWN"
    candidate = str(address).split(",", 1)[0].strip()
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        return "UNKNOWN"
    if ip.is_loopback:
        return "LOOPBACK"
    if ip.is_private or ip.is_link_local:
        return "PRIVATE"
    return "PUBLIC"


def record_http_response(
    *,
    method: str,
    route: str,
    status_code: int,
    body_bytes: int | None,
    remote_addr: str | None = None,
    forwarded_for: str | None = None,
) -> None:
    """Record response body bytes and coarse client scope for a Flask response."""
    global _HTTP_RESPONSE_COUNT, _HTTP_RESPONSE_BYTES, _HTTP_RESPONSE_UNKNOWN_SIZE
    route_key = _bounded_key(route, max_length=160)
    direct_scope = _client_scope(remote_addr)
    forwarded_scope = _client_scope(forwarded_for)
    scope_key = f"remote:{direct_scope}|forwarded:{forwarded_scope}"
    size = None if body_bytes is None else max(0, int(body_bytes))
    with _LOCK:
        _HTTP_RESPONSE_COUNT += 1
        _bump(_HTTP_RESPONSE_COUNT_BY_ROUTE, route_key, 1)
        _bump(_HTTP_RESPONSE_COUNT_BY_CLIENT_SCOPE, scope_key, 1)
        if size is None:
            _HTTP_RESPONSE_UNKNOWN_SIZE += 1
        else:
            _HTTP_RESPONSE_BYTES += size
            _bump(_HTTP_RESPONSE_BY_ROUTE, route_key, size)
            _bump(_HTTP_RESPONSE_BY_CLIENT_SCOPE, scope_key, size)


def snapshot() -> dict[str, Any]:
    """Return bounded application estimates plus separate OS-level network counters."""
    with _LOCK:
        payload = {
            "scope": "process_since_start",
            "measurement_note": (
                "Application payload estimates only; excludes TLS/TCP/IP framing, "
                "Postgres protocol overhead, and response bytes received by Render. "
                "See network_transport for separate Linux interface/TCP_INFO counters."
            ),
            "service_initiated_http_requests": {
                "count": _HTTP_REQUEST_CALLS,
                "estimated_payload_bytes_attempted": _HTTP_REQUEST_BYTES,
                "estimated_payload_mb_attempted": round(_HTTP_REQUEST_BYTES / 1_000_000, 4),
                "body_size_unknown_count": _HTTP_REQUEST_UNKNOWN_BODY,
                "estimated_payload_bytes_by_host": dict(_HTTP_REQUEST_BY_HOST),
                "estimated_payload_bytes_by_host_path": dict(_HTTP_REQUEST_BY_HOST_PATH),
            },
            "postgres_evidence_writes": {
                "record_count": _POSTGRES_WRITE_RECORDS,
                "json_payload_bytes_sent": _POSTGRES_WRITE_BYTES,
                "json_payload_mb_sent": round(_POSTGRES_WRITE_BYTES / 1_000_000, 4),
                "json_payload_bytes_by_evidence_type": dict(_POSTGRES_WRITE_BY_TYPE),
                "record_count_by_evidence_type": dict(_POSTGRES_WRITE_RECORDS_BY_TYPE),
            },
            "postgres_query_requests": {
                "query_count": _POSTGRES_QUERY_COUNT,
                "estimated_request_bytes": _POSTGRES_QUERY_REQUEST_BYTES,
                "estimated_request_mb": round(_POSTGRES_QUERY_REQUEST_BYTES / 1_000_000, 4),
                "sql_text_bytes": _POSTGRES_QUERY_SQL_BYTES,
                "parameter_bytes": _POSTGRES_QUERY_PARAMETER_BYTES,
                "query_count_by_evidence_type": dict(_POSTGRES_QUERY_COUNT_BY_TYPE),
                "estimated_request_bytes_by_evidence_type": dict(_POSTGRES_QUERY_BYTES_BY_TYPE),
                "query_count_by_evidence_type_operation": dict(_POSTGRES_QUERY_COUNT_BY_OPERATION),
            },
            "postgres_evidence_reads": {
                "query_count": _POSTGRES_READ_QUERIES,
                "returned_row_count": _POSTGRES_READ_ROWS,
                "json_payload_bytes_returned": _POSTGRES_READ_BYTES,
                "json_payload_mb_returned": round(_POSTGRES_READ_BYTES / 1_000_000, 4),
                "query_count_by_evidence_type": dict(_POSTGRES_READ_QUERIES_BY_TYPE),
                "returned_rows_by_evidence_type": dict(_POSTGRES_READ_ROWS_BY_TYPE),
                "json_payload_bytes_by_evidence_type": dict(_POSTGRES_READ_BYTES_BY_TYPE),
                "query_count_by_evidence_type_operation": dict(_POSTGRES_READ_QUERIES_BY_OPERATION),
            },
            "http_responses": {
                "count": _HTTP_RESPONSE_COUNT,
                "body_bytes_sent": _HTTP_RESPONSE_BYTES,
                "body_mb_sent": round(_HTTP_RESPONSE_BYTES / 1_000_000, 4),
                "unknown_body_size_count": _HTTP_RESPONSE_UNKNOWN_SIZE,
                "body_bytes_by_route": dict(_HTTP_RESPONSE_BY_ROUTE),
                "response_count_by_route": dict(_HTTP_RESPONSE_COUNT_BY_ROUTE),
                "body_bytes_by_client_scope": dict(_HTTP_RESPONSE_BY_CLIENT_SCOPE),
                "response_count_by_client_scope": dict(_HTTP_RESPONSE_COUNT_BY_CLIENT_SCOPE),
            },
        }

    # Keep OS inspection outside the egress-counter lock. It only reads procfs
    # and TCP_INFO from duplicated descriptors; it never sends network traffic.
    try:
        from render_network_metrics import snapshot as _network_snapshot

        payload["network_transport"] = _network_snapshot()
    except Exception as exc:  # diagnostics must never affect Paper execution
        payload["network_transport"] = {
            "available": False,
            "error": type(exc).__name__,
        }
    return payload


__all__ = ["record_http_request", "record_postgres_write", "record_postgres_query", "record_postgres_read", "record_http_response", "snapshot"]
