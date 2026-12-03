"""Runtime defaults and process-wide Binance REST protection."""

import logging
import os
import threading
import time
from collections import deque
from urllib.parse import parse_qs, urlparse

# sitecustomize can be loaded by Python during the build, before application
# dependencies have been installed. Do not make the build depend on requests.
try:
    import requests
except ImportError:  # pragma: no cover - only relevant during dependency install
    requests = None

# Record DNS-to-host associations so active TCP sockets can be attributed to
# their public destination. The tracker only retains hostname/IP/port metadata.
try:
    import socket
    from render_network_metrics import record_dns_resolution as _record_dns_resolution

    if not getattr(socket.getaddrinfo, "_render_dns_traced", False):
        _ORIGINAL_SOCKET_GETADDRINFO = socket.getaddrinfo

        def _render_traced_getaddrinfo(host, port, *args, **kwargs):
            result = _ORIGINAL_SOCKET_GETADDRINFO(host, port, *args, **kwargs)
            try:
                _record_dns_resolution(host, port, result)
            except Exception:
                pass
            return result

        _render_traced_getaddrinfo._render_dns_traced = True
        socket.getaddrinfo = _render_traced_getaddrinfo
except Exception:  # pragma: no cover - procfs/network attribution is optional
    _record_dns_resolution = None

def _record_render_external_http_request(method, url, kwargs) -> None:
    # Import lazily: importing the core package during sitecustomize startup
    # would also start its delayed market-data bootstrap thread too early.
    try:
        from core.render_egress_metrics import record_http_request

        record_http_request(
            method=method,
            url=str(url),
            params=kwargs.get("params"),
            headers=kwargs.get("headers"),
            data=kwargs.get("data"),
            json_payload=kwargs.get("json"),
        )
    except Exception:
        # Diagnostic counters must never block an exchange or service request.
        pass


os.environ.setdefault("BINANCE_REST_URL", "https://data-api.binance.vision")

_BINANCE_BLOCK_LOCK = threading.RLock()
_BINANCE_BLOCK_UNTIL = 0.0
_BINANCE_DEFAULT_RETRY = 300.0

# Process-wide observability for every real/synthetic Binance HTTP request.
# The weight header is an IP-level cumulative counter, not a per-request cost;
# we therefore retain both the raw header and the best-effort delta between
# consecutive real Binance responses.
_BINANCE_METRICS_LOCK = threading.RLock()
_BINANCE_METRICS_STARTED_AT = time.time()
_BINANCE_METRICS_TOTAL = 0
_BINANCE_METRICS_REAL = 0
_BINANCE_METRICS_SYNTHETIC = 0
_BINANCE_METRICS_STATUS_COUNTS: dict[str, int] = {}
_BINANCE_METRICS_PATH_COUNTS: dict[str, int] = {}
_BINANCE_METRICS_PATH_WEIGHT_DELTA: dict[str, int] = {}
_BINANCE_METRICS_LAST_WEIGHT_1M: int | None = None
_BINANCE_METRICS_LAST_WEIGHT_AT: float | None = None
_BINANCE_METRICS_WEIGHT_DELTA_SUM = 0
_BINANCE_METRICS_EVENTS = deque(maxlen=1000)
_BINANCE_REQUEST_WEIGHT_LIMIT_1M = 6000
_BINANCE_KNOWN_ENDPOINT_WEIGHTS = {"/api/v3/ticker/24hr": 2, "/api/v3/klines": 2}
_BINANCE_METRICS_LAST_SUMMARY_AT = 0.0


def _is_binance_market_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == "data-api.binance.vision" or host.endswith(".binance.com") or host == "binance.com"


def _request_descriptor(url: str) -> tuple[str, dict[str, str]]:
    """Return path and a small safe subset of query metadata without secrets."""
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    descriptor: dict[str, str] = {}
    if "symbol" in query and query["symbol"]:
        descriptor["symbol"] = query["symbol"][0]
    if "interval" in query and query["interval"]:
        descriptor["interval"] = query["interval"][0]
    if "limit" in query and query["limit"]:
        descriptor["limit"] = query["limit"][0]
    if "symbols" in query and query["symbols"]:
        raw_symbols = query["symbols"][0]
        try:
            import json
            parsed_symbols = json.loads(raw_symbols)
            if isinstance(parsed_symbols, list):
                descriptor["symbols_count"] = str(len(parsed_symbols))
        except Exception:
            descriptor["symbols_count"] = "?"
    return parsed.path or "/", descriptor


def _record_binance_request(*, method: str, url: str, response, synthetic: bool, elapsed_ms: float) -> None:
    global _BINANCE_METRICS_TOTAL, _BINANCE_METRICS_REAL, _BINANCE_METRICS_SYNTHETIC
    global _BINANCE_METRICS_LAST_WEIGHT_1M, _BINANCE_METRICS_LAST_WEIGHT_AT
    global _BINANCE_METRICS_WEIGHT_DELTA_SUM, _BINANCE_METRICS_LAST_SUMMARY_AT

    path, descriptor = _request_descriptor(url)
    status = int(getattr(response, "status_code", 0) or 0)
    weight_raw = response.headers.get("X-MBX-USED-WEIGHT-1M")
    try:
        weight_1m = int(weight_raw) if weight_raw is not None else None
    except (TypeError, ValueError):
        weight_1m = None

    with _BINANCE_METRICS_LOCK:
        _BINANCE_METRICS_TOTAL += 1
        if synthetic:
            _BINANCE_METRICS_SYNTHETIC += 1
        else:
            _BINANCE_METRICS_REAL += 1
        status_key = str(status)
        _BINANCE_METRICS_STATUS_COUNTS[status_key] = _BINANCE_METRICS_STATUS_COUNTS.get(status_key, 0) + 1
        _BINANCE_METRICS_PATH_COUNTS[path] = _BINANCE_METRICS_PATH_COUNTS.get(path, 0) + 1

        delta = None
        weight_reset = False
        if not synthetic and weight_1m is not None:
            previous = _BINANCE_METRICS_LAST_WEIGHT_1M
            if previous is not None and weight_1m >= previous:
                # This is the observed change in Binance's IP-wide counter
                # since the previous response. It is not necessarily caused by
                # this process, so it is diagnostic rather than an own-request
                # weight measurement.
                delta = max(0, int(weight_1m - previous))
            elif previous is not None and weight_1m < previous:
                # The one-minute IP counter rolled over/reset. The new raw
                # value is not attributable to this request.
                weight_reset = True
            _BINANCE_METRICS_LAST_WEIGHT_1M = weight_1m
            _BINANCE_METRICS_LAST_WEIGHT_AT = time.time()
            if delta is not None:
                _BINANCE_METRICS_WEIGHT_DELTA_SUM += delta
                _BINANCE_METRICS_PATH_WEIGHT_DELTA[path] = _BINANCE_METRICS_PATH_WEIGHT_DELTA.get(path, 0) + delta

        event = {
            "at": time.time(),
            "method": str(method).upper(),
            "path": path,
            "params": descriptor,
            "status": status,
            "synthetic": bool(synthetic),
            "elapsed_ms": round(float(elapsed_ms), 1),
            "weight_1m": weight_1m,
            "weight_delta_from_previous_response": delta,
            "weight_reset_detected": bool(weight_reset),
            "estimated_request_weight": _BINANCE_KNOWN_ENDPOINT_WEIGHTS.get(path),
        }
        _BINANCE_METRICS_EVENTS.append(event)

        now = time.time()
        if now - _BINANCE_METRICS_LAST_SUMMARY_AT >= 60.0:
            _BINANCE_METRICS_LAST_SUMMARY_AT = now
            summary = {
                "uptime_s": round(now - _BINANCE_METRICS_STARTED_AT, 1),
                "total": _BINANCE_METRICS_TOTAL,
                "real": _BINANCE_METRICS_REAL,
                "synthetic": _BINANCE_METRICS_SYNTHETIC,
                "status": dict(_BINANCE_METRICS_STATUS_COUNTS),
                "paths": dict(_BINANCE_METRICS_PATH_COUNTS),
                "observed_weight_delta_sum": _BINANCE_METRICS_WEIGHT_DELTA_SUM,
                "last_weight_1m": _BINANCE_METRICS_LAST_WEIGHT_1M,
                "last_weight_at": _BINANCE_METRICS_LAST_WEIGHT_AT,
            }
        else:
            summary = None

    # Render receives stdout; keep the log line compact and avoid dumping full
    # query strings or headers. Endpoint-level counts remain enough to identify
    # whether ticker, klines, or another Binance path is driving traffic.
    print(
        "[BINANCE-METRICS] request "
        f"method={str(method).upper()} path={path} status={status} "
        f"synthetic={int(synthetic)} elapsed_ms={float(elapsed_ms):.1f} "
        f"weight_1m={weight_1m if weight_1m is not None else 'NA'} "
        f"weight_delta={delta if delta is not None else 'NA'} params={descriptor}",
        flush=True,
    )
    if summary is not None:
        # Emit the rolling local-vs-IP-weight view with each periodic summary.
        # This is diagnostic only and does not throttle or alter execution.
        summary["rolling_60s"] = _rolling_binance_request_diagnostics()
        print(f"[BINANCE-METRICS] summary {summary}", flush=True)


def _rolling_binance_request_diagnostics(now: float | None = None) -> dict:
    """Compare this process's recent outbound requests with Binance's IP-wide header."""
    current = time.time() if now is None else float(now)
    cutoff = current - 60.0
    with _BINANCE_METRICS_LOCK:
        recent = [
            event for event in _BINANCE_METRICS_EVENTS
            if not bool(event.get("synthetic")) and float(event.get("at", 0.0)) >= cutoff
        ]
        path_counts: dict[str, int] = {}
        estimated_known_weight = 0
        for event in recent:
            path = str(event.get("path") or "")
            path_counts[path] = path_counts.get(path, 0) + 1
            base_weight = _BINANCE_KNOWN_ENDPOINT_WEIGHTS.get(path)
            if base_weight is not None:
                estimated_known_weight += int(base_weight)
        last_header = _BINANCE_METRICS_LAST_WEIGHT_1M
    return {
        "window_seconds": 60,
        "own_real_requests": len(recent),
        "own_requests_by_path": path_counts,
        "own_estimated_known_weight": estimated_known_weight,
        "binance_ip_weight_limit_1m": _BINANCE_REQUEST_WEIGHT_LIMIT_1M,
        "last_observed_ip_weight_1m": last_header,
        "ip_weight_over_limit": bool(
            last_header is not None and int(last_header) >= _BINANCE_REQUEST_WEIGHT_LIMIT_1M
        ),
    }


def binance_metrics_snapshot() -> dict:
    """Return a JSON-safe in-process snapshot for diagnostics."""
    with _BINANCE_METRICS_LOCK:
        snapshot = {
            "started_at": _BINANCE_METRICS_STARTED_AT,
            "uptime_seconds": round(max(0.0, time.time() - _BINANCE_METRICS_STARTED_AT), 1),
            "total_requests_seen": _BINANCE_METRICS_TOTAL,
            "real_outbound_requests": _BINANCE_METRICS_REAL,
            "synthetic_circuit_responses": _BINANCE_METRICS_SYNTHETIC,
            "status_counts": dict(_BINANCE_METRICS_STATUS_COUNTS),
            "path_counts": dict(_BINANCE_METRICS_PATH_COUNTS),
            "path_observed_weight_delta": dict(_BINANCE_METRICS_PATH_WEIGHT_DELTA),
            "observed_weight_delta_sum": _BINANCE_METRICS_WEIGHT_DELTA_SUM,
            "last_weight_1m": _BINANCE_METRICS_LAST_WEIGHT_1M,
            "last_weight_timestamp": _BINANCE_METRICS_LAST_WEIGHT_AT,
            "recent_events": list(_BINANCE_METRICS_EVENTS),
        }
    snapshot["rolling_60s"] = _rolling_binance_request_diagnostics()
    return snapshot


if requests is not None:
    def _retry_after(response) -> float:
        value = response.headers.get("Retry-After") if response is not None else None
        try:
            return max(1.0, float(value))
        except (TypeError, ValueError):
            return _BINANCE_DEFAULT_RETRY

    def _synthetic_block_response(url: str, remaining: float) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response.headers["Retry-After"] = str(max(1, int(remaining)))
        response.headers["X-Shadow-Binance-Circuit"] = "open"
        response.url = str(url)
        # Both protected market-data consumers already interpret an empty JSON
        # list as no available market data. Returning a successful empty payload
        # keeps the circuit state local to this layer and prevents upper guards
        # from mistaking our own synthetic block for a new Binance 418/429.
        response._content = b"[]"
        response.encoding = "utf-8"
        return response

    _original_session_request = requests.sessions.Session.request

    def _protected_session_request(self, method, url, **kwargs):
        global _BINANCE_BLOCK_UNTIL
        url_string = str(url)
        is_binance = _is_binance_market_host(url_string)
        started = time.monotonic()
        synthetic = False
        if is_binance:
            with _BINANCE_BLOCK_LOCK:
                remaining = _BINANCE_BLOCK_UNTIL - time.time()
            if remaining > 0:
                synthetic = True
                response = _synthetic_block_response(url_string, remaining)
                _record_binance_request(
                    method=method,
                    url=url_string,
                    response=response,
                    synthetic=True,
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
                return response

        _record_render_external_http_request(method, url_string, kwargs)
        response = _original_session_request(self, method, url, **kwargs)

        if is_binance:
            _record_binance_request(
                method=method,
                url=str(getattr(response, "url", url_string) or url_string),
                response=response,
                synthetic=False,
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )
            if response.status_code in {418, 429}:
                retry_after = _retry_after(response)
                with _BINANCE_BLOCK_LOCK:
                    _BINANCE_BLOCK_UNTIL = max(_BINANCE_BLOCK_UNTIL, time.time() + retry_after)
        return response

    requests.sessions.Session.request = _protected_session_request


# Keep a conventional logger import available to code that introspects
# sitecustomize during diagnostics; request metrics are emitted with print so
# they remain visible even before application logging is configured.
logging.getLogger("BinanceRequestMetrics")