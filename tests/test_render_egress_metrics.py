from __future__ import annotations

import json

from core import render_egress_metrics


def test_external_http_request_metrics_count_estimated_bytes_without_retaining_secrets():
    before = render_egress_metrics.snapshot()["service_initiated_http_requests"]
    render_egress_metrics.record_http_request(
        method="POST",
        url="https://api.telegram.org/bot123456:private-token/sendMessage",
        headers={"Content-Type": "application/json"},
        json_payload={"text": "paper status"},
    )
    after = render_egress_metrics.snapshot()["service_initiated_http_requests"]

    assert after["count"] == before["count"] + 1
    assert after["estimated_payload_bytes_attempted"] > before["estimated_payload_bytes_attempted"]
    assert after["estimated_payload_bytes_by_host"]["api.telegram.org"] > 0
    safe_snapshot = json.dumps(render_egress_metrics.snapshot(), sort_keys=True)
    assert "private-token" not in safe_snapshot
    assert "123456" not in safe_snapshot
    assert "bot<redacted>" in safe_snapshot


def test_http_response_metrics_separate_direct_and_forwarded_client_scope():
    before = render_egress_metrics.snapshot()["http_responses"]
    render_egress_metrics.record_http_response(
        method="GET",
        route="/health/paper",
        status_code=200,
        body_bytes=1536,
        remote_addr="10.231.24.60",
        forwarded_for="8.8.8.8",
    )
    after = render_egress_metrics.snapshot()["http_responses"]

    assert after["count"] == before["count"] + 1
    assert after["body_bytes_sent"] == before["body_bytes_sent"] + 1536
    assert after["body_bytes_by_route"]["/health/paper"] >= 1536
    assert after["response_count_by_client_scope"]["remote:PRIVATE|forwarded:PUBLIC"] >= 1


def test_unknown_streamed_response_size_is_counted_without_guessing():
    before = render_egress_metrics.snapshot()["http_responses"]
    render_egress_metrics.record_http_response(
        method="GET",
        route="/stream",
        status_code=200,
        body_bytes=None,
        remote_addr=None,
    )
    after = render_egress_metrics.snapshot()["http_responses"]

    assert after["unknown_body_size_count"] == before["unknown_body_size_count"] + 1


def test_process_initiated_http_request_wrapper_records_only_real_requests(monkeypatch):
    import sitecustomize

    class FakeResponse:
        status_code = 200
        headers = {}
        url = "https://example.org/health"

    before = render_egress_metrics.snapshot()["service_initiated_http_requests"]

    monkeypatch.setattr(
        sitecustomize,
        "_original_session_request",
        lambda self, method, url, **kwargs: FakeResponse(),
    )

    response = sitecustomize._protected_session_request(
        object(),
        "POST",
        "https://example.org/health",
        json={"check": True},
    )
    after = render_egress_metrics.snapshot()["service_initiated_http_requests"]

    assert response.status_code == 200
    assert after["count"] == before["count"] + 1
    assert after["estimated_payload_bytes_by_host"]["example.org"] > 0


def test_metric_key_cardinality_stays_bounded_with_headroom_for_venue_namespaces():
    from collections import Counter

    counter = Counter()
    for index in range(200):
        render_egress_metrics._bump(counter, f"VENUE_EVIDENCE_{index}", 1)

    assert len(counter) == 81
    assert counter["OTHER"] == 120
