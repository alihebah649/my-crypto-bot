from __future__ import annotations

import pytest

from core.single_venue_bot import (
    apply_low_egress_defaults,
    create_venue_components,
    normalize_venue,
)


def test_single_venue_components_only_create_the_selected_exchange_feed():
    bybit = create_venue_components("BYBIT", ["BTCUSDT", "ETHUSDT"])
    try:
        assert set(bybit) == {"bybit_stream", "bybit_client"}
        assert bybit["bybit_stream"].symbols == ("BTCUSDT", "ETHUSDT")
        assert bybit["bybit_stream"].intervals == ("5m", "15m", "1h", "4h")
    finally:
        bybit["bybit_client"].close()

    okx = create_venue_components("OKX", ["BTCUSDT", "ETHUSDT"])
    try:
        assert set(okx) == {"okx_stream", "okx_client"}
        assert okx["okx_stream"].symbols == ("BTCUSDT", "ETHUSDT")
        assert okx["okx_stream"].intervals == ("5m", "15m", "1h", "4h")
        assert okx["okx_stream"].business_base_url.endswith("/ws/v5/business")
    finally:
        okx["okx_client"].close()


def test_standalone_entrypoint_rejects_binance_and_unknown_venues():
    with pytest.raises(ValueError, match="BYBIT or OKX"):
        normalize_venue("BINANCE")
    with pytest.raises(ValueError, match="BYBIT or OKX"):
        create_venue_components("UNKNOWN", ["BTCUSDT"])


def test_low_egress_defaults_force_rest_tickers_at_30_seconds():
    env = {
        "PAPER_HOSTED_LAB_TICKER_TRANSPORT": "WEBSOCKET",
        "PAPER_HOSTED_LAB_TICKER_POLL_INTERVAL_SECONDS": "5",
    }
    apply_low_egress_defaults(env)
    assert env["PAPER_HOSTED_LAB_TICKER_TRANSPORT"] == "REST_POLL"
    assert env["PAPER_HOSTED_LAB_TICKER_POLL_INTERVAL_SECONDS"] == "30"
    assert env["PAPER_HOSTED_LAB_SCAN_BATCH"] == "4"



def test_standalone_runtime_allows_monitor_only_without_neon(monkeypatch):
    import core.single_venue_bot as single_venue_bot

    class FakeRunner:
        def __init__(self, **kwargs):
            assert kwargs["database_url"] is None
            assert kwargs["monitor_only"] is True
            self.enabled = True
            self.start_error = None
            self.labs = {"BYBIT": object()}

    monkeypatch.setattr(single_venue_bot, "HostedPaperLabRunner", FakeRunner)
    runtime = single_venue_bot.SingleVenuePaperBotRuntime(
        venue="BYBIT",
        database_url=None,
        monitor_only=True,
        components={"bybit_stream": object(), "bybit_client": object()},
    )
    assert runtime.lab is not None
    assert runtime.coordinator is None


def test_standalone_runtime_still_requires_neon_outside_monitor_only():
    from core.single_venue_bot import SingleVenuePaperBotRuntime

    with pytest.raises(ValueError, match="required outside monitor-only mode"):
        SingleVenuePaperBotRuntime(
            venue="BYBIT",
            database_url=None,
            monitor_only=False,
            components={"bybit_stream": object(), "bybit_client": object()},
        )
