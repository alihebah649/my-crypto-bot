import pytest

from core.paper_execution_telemetry import (
    build_entry_execution_telemetry,
    build_exit_execution_telemetry,
    build_market_snapshot,
)


def test_market_snapshot_preserves_quote_and_computes_spread_bps():
    snapshot = build_market_snapshot(
        symbol="btcusdt",
        last_price=100.0,
        bid_price=99.9,
        ask_price=100.1,
        market_data_source="binance",
        market_data_transport="websocket",
        captured_at=1234.0,
        received_at=1233.5,
        event_time=1233500,
    )

    assert snapshot["symbol"] == "BTCUSDT"
    assert snapshot["spread_bps"] == pytest.approx(20.0)
    assert snapshot["spread_percent"] == pytest.approx(0.2)
    assert snapshot["market_data_source"] == "BINANCE"
    assert snapshot["market_data_transport"] == "WEBSOCKET"
    assert snapshot["received_at"] == 1233.5


def test_entry_telemetry_measures_last_fill_against_ask_without_applying_slippage():
    snapshot = build_market_snapshot(
        symbol="ETHUSDT",
        last_price=100.0,
        bid_price=99.9,
        ask_price=100.1,
    )
    telemetry = build_entry_execution_telemetry(
        market_snapshot=snapshot,
        requested_price=100.0,
        fill_price=100.0,
        quantity=2.0,
        commission=0.2,
        fee_rate=0.001,
    )

    assert telemetry["execution_model"] == "PAPER_LAST_PRICE_NO_SLIPPAGE"
    assert telemetry["slippage_applied"] is False
    assert telemetry["reference_price_basis"] == "ASK"
    assert telemetry["fill_vs_reference_bps"] < 0
    assert telemetry["commission"] == 0.2


def test_exit_telemetry_measures_bid_gap_to_stop_and_preserves_fill():
    snapshot = build_market_snapshot(
        symbol="SOLUSDT",
        last_price=94.0,
        bid_price=93.9,
        ask_price=94.1,
    )
    telemetry = build_exit_execution_telemetry(
        market_snapshot=snapshot,
        trigger_price=96.0,
        fill_price=96.0,
        stop_price=96.0,
        exit_reason="STOP_LOSS",
        commission=0.1,
        commission_estimated=False,
        fee_rate=0.001,
    )

    assert telemetry["execution_model"] == "PAPER_DECISION_PRICE_NO_SLIPPAGE"
    assert telemetry["fill_price"] == 96.0
    assert telemetry["slippage_applied"] is False
    assert telemetry["fill_vs_reference_bps"] > 0
    assert telemetry["observed_bid_vs_stop_bps"] < 0
    assert telemetry["commission_estimated"] is False


def test_missing_bid_ask_are_not_silently_replaced_with_last_price():
    snapshot = build_market_snapshot(
        symbol="BTCUSDT",
        last_price=100.0,
        bid_price=None,
        ask_price=None,
    )
    assert snapshot["bid_price"] is None
    assert snapshot["ask_price"] is None
    assert snapshot["spread_bps"] is None
