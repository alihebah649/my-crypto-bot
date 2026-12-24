from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.paper_lifecycle_replay import ReplayDataError
from scripts.run_paper_lifecycle_replay import (
    _build_bar_market_conditions,
    _build_decision_snapshots,
    _build_execution_market_conditions,
    run_bundle,
)


def test_cli_parses_bar_close_market_conditions_by_close_timestamp():
    conditions = _build_bar_market_conditions({
        "bar_market_conditions": [
            {
                "symbol": "btcusdt",
                "close_time_ms": 1_700_000_300_000,
                "atr": 2.0,
                "quote_volume_usdt": 1_500_000.0,
                "spread_percent": 0.08,
                "ema100": 99.5,
                "volatility": 0.02,
            }
        ]
    })

    assert list(conditions) == [("BTCUSDT", 1_700_000_300_000)]
    assert conditions[("BTCUSDT", 1_700_000_300_000)].quote_volume_usdt == pytest.approx(
        1_500_000.0
    )


def test_cli_accepts_no_bar_close_rows_but_reports_empty_mapping():
    assert _build_bar_market_conditions({}) == {}
    assert _build_bar_market_conditions({"bar_market_conditions": []}) == {}


def test_cli_rejects_duplicate_bar_close_context_identity():
    row = {
        "symbol": "BTCUSDT",
        "close_time_ms": 1_700_000_300_000,
        "atr": 2.0,
        "quote_volume_usdt": 1_500_000.0,
        "spread_percent": 0.08,
    }
    with pytest.raises(ReplayDataError, match="invalid or duplicate bar market condition identity"):
        _build_bar_market_conditions({"bar_market_conditions": [row, row]})


def test_cli_rejects_missing_bar_close_timestamp():
    with pytest.raises(ReplayDataError, match="close_time_ms must be a positive integer millisecond timestamp"):
        _build_bar_market_conditions({
            "bar_market_conditions": [{
                "symbol": "BTCUSDT",
                "atr": 2.0,
                "quote_volume_usdt": 1_500_000.0,
                "spread_percent": 0.08,
            }]
        })


@pytest.mark.parametrize("bad_timestamp", [True, 1.5, 0, -1, "1.5"])
def test_cli_rejects_non_integer_or_non_positive_bar_close_timestamps(bad_timestamp):
    with pytest.raises(ReplayDataError, match="positive integer millisecond timestamp"):
        _build_bar_market_conditions({
            "bar_market_conditions": [{
                "symbol": "BTCUSDT",
                "close_time_ms": bad_timestamp,
                "atr": 2.0,
                "quote_volume_usdt": 1_500_000.0,
                "spread_percent": 0.08,
            }]
        })


def test_cli_rejects_invalid_open_timestamp_in_execution_context():
    with pytest.raises(ReplayDataError, match="positive integer millisecond timestamp"):
        _build_execution_market_conditions({
            "execution_market_conditions": [{
                "symbol": "BTCUSDT",
                "open_time_ms": 1.25,
                "atr": 2.0,
                "quote_volume_usdt": 1_500_000.0,
                "spread_percent": 0.08,
            }]
        })


def test_cli_bundle_end_to_end_reports_source_mismatch_without_authorizing_entry(tmp_path):
    candle = {
        "open_time": 1_700_000_000_000,
        "close_time": 1_700_000_299_999,
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
        "volume": 1000.0,
        "is_closed": True,
    }
    bundle = {
        "schema_version": 1,
        "venue": "MAIN",
        "initial_cash": 1000.0,
        "market_history": {
            "BTCUSDT": {
                "5m": [candle],
                "15m": [candle],
                "1h": [candle],
                "4h": [candle],
            }
        },
        "decision_snapshots": [{
            "symbol": "BTCUSDT",
            "decision_time_ms": 1_700_000_300_000,
            "snapshot_captured_at_ms": 1_700_000_299_000,
            "price": 100.5,
            "bid": 100.45,
            "ask": 100.55,
            "quote_volume_usdt": 1_000_000.0,
            "spread_percent": 0.0995,
            "market_data_source": "BYBIT",
            "feed_received_at_ms": {
                "ticker": 1_700_000_299_000,
                "5m": 1_700_000_299_000,
                "15m": 1_700_000_299_000,
                "1h": 1_700_000_299_000,
                "4h": 1_700_000_299_000,
                "btc_ticker": 1_700_000_299_000,
                "btc_1h": 1_700_000_299_000,
            },
            "market_breadth_snapshot": {
                "captured_at_ms": 1_700_000_299_000,
                "expected_symbols": ["BTCUSDT"],
                "strategies": {
                    "BTCUSDT": {
                        "captured_at_ms": 1_700_000_299_000,
                        "market_data_source": "BYBIT",
                        "mtf_bias": "BULLISH",
                        "mtf_weighted_bull": 1.0,
                        "mtf_weighted_bear": 0.0,
                    }
                },
                "btc_crashing": False,
            },
        }],
        "execution_market_conditions": [],
        "bar_market_conditions": [],
    }
    input_path = tmp_path / "bundle.json"
    input_path.write_text(json.dumps(bundle), encoding="utf-8")

    report = run_bundle(input_path)

    assert report["venue"] == "MAIN"
    assert report["candidate_scan"]["source_mismatch"] == 1
    assert report["candidate_scan"]["intents_created"] == 0
    assert report["closed_trades"] == 0
    assert report["open_positions"] == 0
    assert report["production_parity_status"] == "NOT_ESTABLISHED"
    assert report["strategy_conclusion_eligible"] is False
    assert report["exit_overlay_coverage"]["paper_profit_protection"] == "REPLAYED"
    assert report["exit_overlay_coverage"]["btc_recovery"] == (
        "NOT_REPLAYED_REQUIRES_SCAN_EVENT_TAPE"
    )
    assert "NO_ACTUAL_PAPER_OUTCOME_RECONCILIATION" in report["strategy_conclusion_blockers"]


def test_cli_schema_is_valid_json_and_documents_venue_isolation():
    schema_path = (
        Path(__file__).resolve().parents[1]
        / "schemas"
        / "paper_lifecycle_replay_bundle.v1.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert schema["$schema"].endswith("2020-12/schema")
    assert schema["properties"]["venue"]["enum"] == ["MAIN", "BINANCE", "BYBIT", "OKX"]
    assert "bar_market_conditions" in schema["properties"]
    assert "market_breadth_snapshot" in schema["$defs"]["decisionSnapshot"]["properties"]


def test_cli_decision_snapshot_requires_breadth_and_hosted_receipt_evidence():
    with pytest.raises(ReplayDataError, match="missing required fields"):
        _build_decision_snapshots({
            "decision_snapshots": [{
                "symbol": "BTCUSDT",
                "decision_time_ms": 1_700_000_000_000,
                "snapshot_captured_at_ms": 1_700_000_000_000,
                "price": 100.0,
                "bid": 99.95,
                "ask": 100.05,
                "quote_volume_usdt": 1_000_000.0,
                "spread_percent": 0.1,
                "market_data_source": "BYBIT",
            }]
        })


def test_cli_rejects_boolean_schema_version(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"schema_version": True}), encoding="utf-8")
    from scripts.run_paper_lifecycle_replay import _load_bundle

    with pytest.raises(ReplayDataError, match="schema_version must be integer 1"):
        _load_bundle(path)


def test_cli_requires_explicit_entry_open_market_fields():
    with pytest.raises(ReplayDataError, match="atr is required"):
        _build_execution_market_conditions({
            "execution_market_conditions": [{
                "symbol": "BTCUSDT",
                "open_time_ms": 1_700_000_000_000,
                "quote_volume_usdt": 1_000_000.0,
                "spread_percent": 0.1,
            }]
        })
