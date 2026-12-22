from __future__ import annotations

import importlib

import pytest


def _candles(now: float, interval_seconds: int, decision_age: float):
    decision_close = int((now - decision_age) * 1000)
    forming_close = int((now + 60.0) * 1000)
    return [
        {
            "open_time": decision_close - interval_seconds * 1000 + 1,
            "close_time": decision_close,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 10.0,
            "is_closed": True,
        },
        {
            "open_time": decision_close + 1,
            "close_time": forming_close,
            "open": 100.5,
            "high": 101.5,
            "low": 100.0,
            "close": 101.0,
            "volume": 4.0,
            "is_closed": False,
        },
    ]


@pytest.mark.parametrize("mode", ["SCALP", "SWING"])
def test_main_entry_gate_blocks_stale_5m_decision_candle(monkeypatch, mode):
    base = importlib.import_module("shadow_main_base")
    now = 1_800_000_000.0
    monkeypatch.setattr(base.time, "time", lambda: now)
    monkeypatch.setattr(base, "_mtf_candles", {})
    monkeypatch.setattr(
        base,
        "score_symbol",
        lambda *args, **kwargs: {
            "signal": "BUY",
            "trade_mode": mode,
            "score": 90,
            "reasons": ["TEST_SIGNAL"],
        },
    )

    result = base._score_symbol_with_mtf(
        "BTCUSDT",
        {"market_data_source": "BINANCE"},
        _candles(now, 900, 600.0),
        _candles(now, 300, 360.0),
    )

    assert result["signal"] == "HOLD"
    assert result["main_entry_freshness"]["allowed"] is False
    assert result["main_entry_freshness"]["reason"] == "MAIN_5M_TRIGGER_STALE_OR_UNKNOWN"
    assert "TEST_SIGNAL" in result["reasons"]


@pytest.mark.parametrize("mode", ["SCALP", "SWING"])
def test_main_entry_gate_blocks_stale_15m_setup_candle(monkeypatch, mode):
    base = importlib.import_module("shadow_main_base")
    now = 1_800_000_000.0
    monkeypatch.setattr(base.time, "time", lambda: now)
    monkeypatch.setattr(base, "_mtf_candles", {})
    monkeypatch.setattr(
        base,
        "score_symbol",
        lambda *args, **kwargs: {
            "signal": "BUY",
            "trade_mode": mode,
            "score": 90,
            "reasons": [],
        },
    )

    result = base._score_symbol_with_mtf(
        "BTCUSDT",
        {"market_data_source": "BINANCE"},
        _candles(now, 900, 1200.0),
        _candles(now, 300, 60.0),
    )

    assert result["signal"] == "HOLD"
    assert result["main_entry_freshness"]["allowed"] is False
    assert result["main_entry_freshness"]["reason"] == "MAIN_15M_SETUP_STALE_OR_UNKNOWN"


@pytest.mark.parametrize("mode", ["SCALP", "SWING"])
def test_main_entry_gate_keeps_buy_when_both_decision_candles_are_recent(monkeypatch, mode):
    base = importlib.import_module("shadow_main_base")
    now = 1_800_000_000.0
    monkeypatch.setattr(base.time, "time", lambda: now)
    monkeypatch.setattr(base, "_mtf_candles", {})
    monkeypatch.setattr(
        base,
        "score_symbol",
        lambda *args, **kwargs: {
            "signal": "BUY",
            "trade_mode": mode,
            "score": 90,
            "reasons": [],
        },
    )

    result = base._score_symbol_with_mtf(
        "BTCUSDT",
        {"market_data_source": "BINANCE"},
        _candles(now, 900, 600.0),
        _candles(now, 300, 180.0),
    )

    assert result["signal"] == "BUY"
    assert result["main_entry_freshness"]["allowed"] is True
    assert result["main_entry_freshness"]["reason"] == "PASS"
