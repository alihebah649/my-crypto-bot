from __future__ import annotations

import pytest

from engine.paper_lifecycle_replay import ReplayDataError
from scripts.run_paper_lifecycle_replay import _build_bar_market_conditions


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
