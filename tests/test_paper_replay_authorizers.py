from __future__ import annotations

from types import SimpleNamespace

import pytest

import dual_mode_strategy
from engine.paper_lifecycle_replay import (
    HistoricalCandleBook,
    ReplayAuthorizationCandidate,
)
from engine.paper_replay_authorizers import (
    HostedPaperReplayAuthorizer,
    MainPaperReplayAuthorizer,
)


class _AllowBrain:
    def evaluate_entry(self, *args, **kwargs):
        return SimpleNamespace(
            allowed=True,
            brain_reason="FIXTURE_BRAIN_ALLOW",
            to_dict=lambda: {
                "allowed": True,
                "brain_reason": "FIXTURE_BRAIN_ALLOW",
            },
        )


class _BlockBrain:
    def evaluate_entry(self, *args, **kwargs):
        return SimpleNamespace(
            allowed=False,
            brain_reason="FIXTURE_BRAIN_BLOCK",
            to_dict=lambda: {
                "allowed": False,
                "brain_reason": "FIXTURE_BRAIN_BLOCK",
            },
        )


def _history_rows(*, decision_time_ms, count, interval_ms):
    last_close = decision_time_ms - 1_000
    rows = []
    for index in range(count):
        close_time = last_close - ((count - index - 1) * interval_ms)
        high = 110.0 if index == count // 2 else 104.0
        rows.append({
            "open_time": close_time - interval_ms + 1,
            "close_time": close_time,
            "open": 100.0,
            "high": high,
            "low": 99.0,
            "close": 100.1,
            "volume": 1000.0,
            "is_closed": True,
        })
    return rows


def _book_and_candidate(*, venue="BINANCE", score=70.0, mode="SCALP"):
    decision = 1_700_000_000_000
    data = {
        "BTCUSDT": {
            "5m": _history_rows(
                decision_time_ms=decision, count=20, interval_ms=300_000
            ),
            "15m": _history_rows(
                decision_time_ms=decision, count=100, interval_ms=900_000
            ),
            "1h": _history_rows(
                decision_time_ms=decision, count=30, interval_ms=3_600_000
            ),
            "4h": _history_rows(
                decision_time_ms=decision, count=30, interval_ms=14_400_000
            ),
        }
    }
    book = HistoricalCandleBook(data)
    expected_symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    breadth_strategies = {}
    for breadth_symbol in expected_symbols:
        record = _scored()
        record["market_data_source"] = venue
        record["captured_at_ms"] = decision - 500
        breadth_strategies[breadth_symbol] = record
    market_breadth_snapshot = {
        "captured_at_ms": decision - 500,
        "expected_symbols": list(expected_symbols),
        "strategies": breadth_strategies,
        "btc_crashing": False,
    }
    candidate = ReplayAuthorizationCandidate(
        decision_time_ms=decision,
        symbol="BTCUSDT",
        trade_mode=mode,
        score=score,
        stop_loss=96.0,
        snapshot_captured_at_ms=decision - 500,
        strategy_snapshot={
            "price": 100.0,
            "market_data_source": venue,
            "decision_spread_percent": 0.05,
        },
        decision_feed_received_at_ms={
            "ticker": decision - 1_000,
            "5m": decision - 1_000,
            "15m": decision - 1_000,
            "1h": decision - 1_000,
            "4h": decision - 1_000,
            "btc_ticker": decision - 1_000,
            "btc_1h": decision - 1_000,
        },
        market_breadth_snapshot=market_breadth_snapshot,
        active_positions=(),
        closed_positions=(),
    )
    from engine.paper_lifecycle_replay import HistoricalCandleView
    return book, candidate, HistoricalCandleView(book, decision)


def _scored(*, scalp_score=70.0, swing_score=70.0, scalp_signal="BUY", swing_signal="HOLD"):
    return {
        "symbol": "BTCUSDT",
        "price": 100.0,
        "atr": 2.0,
        "trade_mode": "SCALP" if scalp_signal == "BUY" else "SWING",
        "score": scalp_score if scalp_signal == "BUY" else swing_score,
        "scalp_score": scalp_score,
        "swing_score": swing_score,
        "scalp_signal": scalp_signal,
        "swing_signal": swing_signal,
        "scalp_confirmed_reversal": True,
        "scalp_recovery_confirmation": True,
        "scalp_recovery_trigger_count": 3,
        "scalp_recovery_trigger_reasons": ["A", "B", "C"],
        "scalp_structural_confirmation": True,
        "seller_failure_confirmed": True,
        "pattern": "BULLISH_ENGULFING",
        "pattern_confirmed": True,
        "rsi5m": 35.0,
        "rsi": 40.0,
        "volume_ratio_5m": 1.3,
        "volume_ratio": 1.2,
        "ema100": 99.0,
        "mtf_bias": "NEUTRAL",
        "mtf_net": 0,
        "mtf_weighted_bull": 10,
        "mtf_weighted_bear": 10,
        "mtf_higher_timeframes_bearish": False,
        "mtf_higher_timeframes_bullish": False,
        "mtf_aligned_bullish": False,
        "mtf_countertrend_veto": False,
        "mtf_timeframe_bias": {
            "5m": "BULLISH",
            "15m": "NEUTRAL",
            "1h": "NEUTRAL",
            "4h": "NEUTRAL",
        },
        "mtf_patterns": {},
        "scalp_reasons": ["MACRO_SUPPORT", "5M_VOLUME_CONFIRMATION"],
        "swing_reasons": [],
        "reasons": ["SCALP_FIXTURE"],
        "atr5m": 1.0,
        "lower_band": 99.0,
        "middle_band": 100.0,
        "upper_band": 101.0,
        "lower_band_5m": 99.0,
        "middle_band_5m": 100.0,
        "upper_band_5m": 101.0,
    }


def _base_callbacks():
    return {
        "market_regime_provider": lambda candidate, view, score: "NEUTRAL",
        "btc_guard_provider": lambda candidate, view: {
            "ready": True,
            "crashing": False,
            "drop_percent": 0.0,
            "reason": "TEST_PASS",
        },
    }


def test_main_authorizer_recomputes_strategy_and_runs_entry_v2_economics_and_brain(monkeypatch):
    book, candidate, view = _book_and_candidate(venue="BINANCE")
    calls = []

    def fake_score(symbol, ticker, c15, c5, c1h, c4h, **kwargs):
        calls.append((symbol, ticker["lastPrice"], len(c15), len(c5), len(c1h), len(c4h)))
        return _scored()

    monkeypatch.setattr(dual_mode_strategy, "score_symbol", fake_score)
    authorizer = MainPaperReplayAuthorizer(**_base_callbacks(), brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is True
    assert result["reason"] == "MAIN_AUTHORIZED"
    assert result["strategy_recomputed"] is True
    assert result["brain"]["allowed"] is True
    assert result["target_rr"]["status"] == "VALID"
    assert result["economics"]["approved"] is True
    assert calls == [("BTCUSDT", 100.0, 100, 20, 30, 30)]


def test_hosted_authorizer_is_bound_to_its_own_venue_and_history(monkeypatch):
    book, candidate, view = _book_and_candidate(venue="BYBIT")
    seen = []

    def fake_score(symbol, ticker, c15, c5, c1h, c4h, **kwargs):
        seen.append((len(c15), len(c5), len(c1h), len(c4h)))
        return _scored()

    monkeypatch.setattr(dual_mode_strategy, "score_symbol", fake_score)
    authorizer = HostedPaperReplayAuthorizer(
        "BYBIT",
        **_base_callbacks(),
        brain=_AllowBrain(),
    )

    result = authorizer(candidate, view)

    assert result["allowed"] is True
    assert result["venue_profile"] == "BYBIT"
    assert seen == [(100, 20, 30, 30)]


def test_main_authorizer_fails_closed_on_wrong_execution_data_source(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BYBIT")
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = MainPaperReplayAuthorizer(**_base_callbacks(), brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "MARKET_DATA_SOURCE_MISMATCH"


def test_authorizer_fails_closed_when_strategy_score_does_not_match_capture(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BINANCE", score=69.0)
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = MainPaperReplayAuthorizer(**_base_callbacks(), brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "STRATEGY_SCORE_SNAPSHOT_MISMATCH"


def test_authorizer_fails_closed_when_strategy_selects_the_other_lane(monkeypatch):
    _book, candidate, view = _book_and_candidate(
        venue="BYBIT", mode="SWING", score=80.0
    )
    monkeypatch.setattr(
        dual_mode_strategy,
        "score_symbol",
        lambda *args, **kwargs: _scored(
            scalp_signal="BUY", swing_signal="HOLD", swing_score=80.0
        ),
    )
    authorizer = HostedPaperReplayAuthorizer(
        "BYBIT",
        **_base_callbacks(),
        brain=_AllowBrain(),
    )

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "SELECTED_LANE_SIGNAL_NOT_BUY"


def test_authorizer_applies_historical_loss_cooldown_and_same_lane_position(monkeypatch):
    book, candidate, view = _book_and_candidate(venue="BINANCE")
    candidate = ReplayAuthorizationCandidate(
        decision_time_ms=candidate.decision_time_ms,
        symbol=candidate.symbol,
        trade_mode=candidate.trade_mode,
        score=candidate.score,
        stop_loss=candidate.stop_loss,
        snapshot_captured_at_ms=candidate.snapshot_captured_at_ms,
        strategy_snapshot=candidate.strategy_snapshot,
        decision_feed_received_at_ms=candidate.decision_feed_received_at_ms,
        market_breadth_snapshot=candidate.market_breadth_snapshot,
        closed_positions=({
            "symbol": "BTCUSDT",
            "realized_pnl": -1.0,
            "closed_at": (candidate.decision_time_ms / 1000.0) - 60.0,
        },),
    )
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = MainPaperReplayAuthorizer(**_base_callbacks(), brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "LOSS_COOLDOWN"


def test_brain_remains_an_authoritative_pre_risk_gate(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BINANCE")
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = MainPaperReplayAuthorizer(**_base_callbacks(), brain=_BlockBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "BRAIN_AUTHORITY_REJECTED"
    assert result["brain"]["brain_reason"] == "FIXTURE_BRAIN_BLOCK"


def test_authorizer_fails_closed_without_timestamped_full_universe_market_breadth(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BINANCE")
    candidate = ReplayAuthorizationCandidate(
        decision_time_ms=candidate.decision_time_ms,
        symbol=candidate.symbol,
        trade_mode=candidate.trade_mode,
        score=candidate.score,
        stop_loss=candidate.stop_loss,
        snapshot_captured_at_ms=candidate.snapshot_captured_at_ms,
        strategy_snapshot=candidate.strategy_snapshot,
        decision_feed_received_at_ms=candidate.decision_feed_received_at_ms,
        market_breadth_snapshot=None,
    )
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = MainPaperReplayAuthorizer(brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "MARKET_BREADTH_UNAVAILABLE"
    assert result["reason_detail"] == "TIMESTAMPED_MARKET_BREADTH_SNAPSHOT_REQUIRED"


def test_default_authorizer_derives_market_breadth_from_timestamped_full_universe(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BINANCE")
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = MainPaperReplayAuthorizer(brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is True
    assert result["market_regime_source"] == "DERIVED_TIMESTAMPED_FULL_UNIVERSE"
    assert result["market_breadth_evidence"]["symbols"] == 3


def test_hosted_authorizer_rejects_unavailable_btc_guard_context(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="OKX")
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = HostedPaperReplayAuthorizer(
        "OKX",
        market_regime_provider=lambda *_: "NEUTRAL",
        btc_guard_provider=lambda *_: {"ready": False, "crashing": False},
        brain=_AllowBrain(),
    )

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "BTC_GUARD_CONTEXT_UNAVAILABLE"


def test_hosted_authorizer_rejects_missing_or_stale_feed_receipt_timestamps(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BYBIT")
    candidate = ReplayAuthorizationCandidate(
        decision_time_ms=candidate.decision_time_ms,
        symbol=candidate.symbol,
        trade_mode=candidate.trade_mode,
        score=candidate.score,
        stop_loss=candidate.stop_loss,
        snapshot_captured_at_ms=candidate.snapshot_captured_at_ms,
        strategy_snapshot=candidate.strategy_snapshot,
    )
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = HostedPaperReplayAuthorizer(
        "BYBIT",
        **_base_callbacks(),
        brain=_AllowBrain(),
    )

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "DECISION_FEED_RECEIPT_TIMESTAMPS_REQUIRED"


def test_hosted_authorizer_rejects_a_stale_historical_ticker_receipt(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="OKX")
    receipts = dict(candidate.decision_feed_received_at_ms)
    receipts["ticker"] = candidate.decision_time_ms - 61_000
    candidate = ReplayAuthorizationCandidate(
        decision_time_ms=candidate.decision_time_ms,
        symbol=candidate.symbol,
        trade_mode=candidate.trade_mode,
        score=candidate.score,
        stop_loss=candidate.stop_loss,
        snapshot_captured_at_ms=candidate.snapshot_captured_at_ms,
        strategy_snapshot=candidate.strategy_snapshot,
        decision_feed_received_at_ms=receipts,
    )
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = HostedPaperReplayAuthorizer(
        "OKX",
        **_base_callbacks(),
        brain=_AllowBrain(),
    )

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "DECISION_FEED_RECEIPT_STALE"
    assert result["feed_receipt_audit"]["feed"] == "ticker"


def test_main_binance_only_authorizer_does_not_require_cross_venue_alignment(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BINANCE")
    assert "market_data_alignment" not in candidate.strategy_snapshot
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = MainPaperReplayAuthorizer(**_base_callbacks(), brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is True
    assert result["reason"] == "MAIN_AUTHORIZED"


def test_default_hosted_profile_uses_venue_receipts_and_asof_btc_candles(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BYBIT")
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = HostedPaperReplayAuthorizer("BYBIT", brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is True
    assert result["btc_guard"]["ready"] is True
    assert result["btc_guard"]["reason"] == "PASS"
    assert result["market_regime_source"] == "DERIVED_TIMESTAMPED_FULL_UNIVERSE"


def test_authorizer_rejects_a_stale_per_symbol_market_breadth_record(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BINANCE")
    breadth = dict(candidate.market_breadth_snapshot)
    strategies = {
        symbol: dict(record)
        for symbol, record in breadth["strategies"].items()
    }
    strategies["ETHUSDT"]["captured_at_ms"] = candidate.decision_time_ms - 180_001
    breadth["strategies"] = strategies
    candidate = ReplayAuthorizationCandidate(
        decision_time_ms=candidate.decision_time_ms,
        symbol=candidate.symbol,
        trade_mode=candidate.trade_mode,
        score=candidate.score,
        stop_loss=candidate.stop_loss,
        snapshot_captured_at_ms=candidate.snapshot_captured_at_ms,
        strategy_snapshot=candidate.strategy_snapshot,
        decision_feed_received_at_ms=candidate.decision_feed_received_at_ms,
        market_breadth_snapshot=breadth,
    )
    monkeypatch.setattr(dual_mode_strategy, "score_symbol", lambda *args, **kwargs: _scored())
    authorizer = MainPaperReplayAuthorizer(brain=_AllowBrain())

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "MARKET_BREADTH_SYMBOL_SNAPSHOT_STALE_OR_FUTURE"
    assert result["symbol"] == "ETHUSDT"


def test_main_authorizer_mirrors_production_brain_incomplete_context_bypass(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BINANCE")
    candidate = ReplayAuthorizationCandidate(
        decision_time_ms=candidate.decision_time_ms,
        symbol=candidate.symbol,
        trade_mode=candidate.trade_mode,
        score=candidate.score,
        stop_loss=candidate.stop_loss,
        snapshot_captured_at_ms=candidate.snapshot_captured_at_ms,
        strategy_snapshot=candidate.strategy_snapshot,
        decision_feed_received_at_ms=candidate.decision_feed_received_at_ms,
        market_breadth_snapshot=None,
    )
    incomplete_score = _scored()
    incomplete_score.pop("scalp_confirmed_reversal")
    incomplete_score.pop("scalp_recovery_confirmation")

    class NeverCallBrain:
        def evaluate_entry(self, *args, **kwargs):
            raise AssertionError("MAIN production bypass must not invoke Guarded Brain")

    monkeypatch.setattr(
        dual_mode_strategy,
        "score_symbol",
        lambda *args, **kwargs: dict(incomplete_score),
    )
    authorizer = MainPaperReplayAuthorizer(
        market_regime_provider=lambda *args: pytest.fail(
            "market breadth must not be required when MAIN bypasses incomplete Brain context"
        ),
        btc_guard_provider=lambda *_: {
            "ready": True, "crashing": False, "drop_percent": 0.0, "reason": "PASS"
        },
        brain=NeverCallBrain(),
    )

    result = authorizer(candidate, view)

    assert result["allowed"] is True
    assert result["reason"] == "MAIN_AUTHORIZED"
    assert result["market_regime_source"] == "BRAIN_CONTEXT_BYPASS"
    assert result["market_breadth_evidence"]["available"] is False
    assert result["brain_bypassed_incomplete_context"] is True
    assert result["market_regime"] == "UNKNOWN"
    assert result["brain"]["decision_state"] == "BYPASS_INCOMPLETE_CONTEXT"
    assert result["brain"]["allowed"] is True


def test_hosted_authorizer_still_blocks_incomplete_selected_lane_brain_context(monkeypatch):
    _book, candidate, view = _book_and_candidate(venue="BYBIT")
    incomplete_score = _scored()
    incomplete_score.pop("scalp_confirmed_reversal")
    incomplete_score.pop("scalp_recovery_confirmation")
    monkeypatch.setattr(
        dual_mode_strategy,
        "score_symbol",
        lambda *args, **kwargs: dict(incomplete_score),
    )
    authorizer = HostedPaperReplayAuthorizer(
        "BYBIT",
        **_base_callbacks(),
        brain=_AllowBrain(),
    )

    result = authorizer(candidate, view)

    assert result["allowed"] is False
    assert result["reason"] == "BRAIN_CONTEXT_INCOMPLETE"
