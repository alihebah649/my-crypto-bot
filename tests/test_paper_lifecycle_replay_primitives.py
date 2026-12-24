from __future__ import annotations

import time

import pytest

from engine.paper_lifecycle_replay import (
    HistoricalCandleBook,
    ReplayCandle,
    ReplayClock,
    ReplayDataError,
    ReplayExecutionModel,
    ReplayDecisionSnapshot,
    compare_replay_to_actual_paper_outcomes,
    generate_replay_entry_intents,
    run_historical_paper_replay,
    resolve_long_exit,
)


def _row(open_time, close_time, *, opening=100.0, high=102.0, low=99.0, close=101.0, volume=10.0, closed=True):
    return {
        "open_time": open_time,
        "close_time": close_time,
        "open": opening,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "is_closed": closed,
    }


def test_candle_book_only_returns_strictly_closed_bars_as_of_decision_time():
    book = HistoricalCandleBook({
        "btcusdt": {
            "5m": [
                _row(1000, 1299),
                _row(1300, 1599, opening=101, high=103, low=100, close=102),
                _row(1600, 1899, opening=102, high=104, low=101, close=103),
            ]
        }
    })

    # A candle whose close_time equals the decision instant is not yet
    # available to that decision. One millisecond later it is historical.
    selected_at_close = book.as_of("BTCUSDT", "5m", 1599)
    selected_after_close = book.as_of("BTCUSDT", "5m", 1600)

    assert [candle.close_time_ms for candle in selected_at_close] == [1299]
    assert [candle.close_time_ms for candle in selected_after_close] == [1299, 1599]
    assert book.symbols() == ("BTCUSDT",)
    assert book.timeframes("BTCUSDT") == ("5m",)


@pytest.mark.parametrize(
    "row",
    [
        _row(1000, 1299, high=100.5, close=101.0),
        _row(1000, 1299, low=101.5, close=101.0),
        _row(1000, 1299, volume=-1),
        _row(1000, 1299, closed=False),
        _row(1000, 1299, opening=float("nan")),
        _row(1000, 1299, opening=0),
    ],
)
def test_candle_book_rejects_invalid_or_unclosed_candle_rows(row):
    with pytest.raises(ReplayDataError):
        HistoricalCandleBook({"BTCUSDT": {"5m": [row]}})


def test_candle_series_rejects_out_of_order_and_overlapping_bars():
    with pytest.raises(ReplayDataError, match="strictly increasing"):
        HistoricalCandleBook({
            "BTCUSDT": {"5m": [_row(1300, 1599), _row(1000, 1299)]}
        })
    with pytest.raises(ReplayDataError, match="must not overlap"):
        HistoricalCandleBook({
            "BTCUSDT": {"5m": [_row(1000, 1399), _row(1300, 1599)]}
        })


def test_fill_model_charges_fee_on_adverse_spread_and_slippage_adjusted_fill():
    model = ReplayExecutionModel(fee_rate=0.001, slippage_rate=0.002)
    buy = model.fill(side="BUY", quantity=2, reference_price=100, spread_percent=0.2)
    sell = model.fill(side="SELL", quantity=2, reference_price=100, spread_percent=0.2)

    assert buy.fill_price == pytest.approx(100.3)
    assert sell.fill_price == pytest.approx(99.7)
    assert buy.fee == pytest.approx(0.2006)
    assert sell.fee == pytest.approx(0.1994)
    assert buy.slippage_percent == pytest.approx(0.2)


def test_fill_model_rejects_invalid_inputs():
    model = ReplayExecutionModel()
    with pytest.raises(ValueError):
        model.fill(side="SHORT", quantity=1, reference_price=100)
    with pytest.raises(ValueError):
        model.fill(side="BUY", quantity=1, reference_price=0)
    with pytest.raises(ValueError):
        model.fill(side="SELL", quantity=1, reference_price=100, spread_percent=200)


def test_long_exit_uses_open_when_market_gaps_through_stop():
    candle = ReplayCandle.from_mapping(
        "BTCUSDT", "5m",
        _row(1000, 1299, opening=94, high=98, low=93, close=96),
    )

    result = resolve_long_exit(candle, stop_price=95, take_profit_price=110)

    assert result is not None
    assert result.reason == "STOP_LOSS"
    assert result.reference_price == 94
    assert result.gap_through_stop is True
    assert result.intrabar_ambiguity is False


def test_long_exit_prefers_stop_when_both_stop_and_target_are_touched():
    candle = ReplayCandle.from_mapping(
        "BTCUSDT", "5m",
        _row(1000, 1299, opening=100, high=112, low=94, close=108),
    )

    result = resolve_long_exit(candle, stop_price=95, take_profit_price=110)

    assert result is not None
    assert result.reason == "STOP_LOSS"
    assert result.reference_price == 95
    assert result.gap_through_stop is False
    assert result.intrabar_ambiguity is True


def test_long_exit_checks_target_only_after_stop_safety():
    candle = ReplayCandle.from_mapping(
        "BTCUSDT", "5m",
        _row(1000, 1299, opening=100, high=111, low=99, close=110),
    )

    result = resolve_long_exit(candle, stop_price=95, take_profit_price=110)

    assert result is not None
    assert result.reason == "TAKE_PROFIT"
    assert result.reference_price == 110


def test_replay_clock_virtualizes_and_restores_global_time_even_after_exception():
    original = time.time
    clock = ReplayClock(1000.0)

    with pytest.raises(RuntimeError, match="test failure"):
        with clock.activate():
            assert time.time() == 1000.0
            clock.advance_to_ms(2_000_000)
            assert time.time() == 2000.0
            raise RuntimeError("test failure")

    assert time.time is original
    assert time.time() != 2000.0


def test_replay_clock_rejects_backwards_time_and_recursive_activation():
    clock = ReplayClock(1000.0)
    with pytest.raises(ValueError, match="backwards"):
        clock.advance_to(999.0)

    with clock.activate():
        with pytest.raises(RuntimeError, match="recursively"):
            with clock.activate():
                pass


def test_candle_book_rejects_duplicate_buckets_after_symbol_normalization():
    with pytest.raises(ReplayDataError, match="duplicate normalized"):
        HistoricalCandleBook({
            "btcusdt": {"5m": [_row(1000, 1299)]},
            "BTCUSDT": {"5m": [_row(2000, 2299)]},
        })


def test_candle_book_rejects_non_iterable_candle_rows_with_domain_error():
    with pytest.raises(ReplayDataError, match="must be iterable"):
        HistoricalCandleBook({"BTCUSDT": {"5m": None}})



def test_candle_book_rejects_zero_duration_candles():
    with pytest.raises(ReplayDataError, match="greater than open_time"):
        HistoricalCandleBook({
            "BTCUSDT": {"5m": [_row(1000, 1000)]}
        })


def test_replay_clock_exposes_activation_state():
    clock = ReplayClock(1000.0)
    assert clock.active is False
    with clock.activate():
        assert clock.active is True
    assert clock.active is False


from engine.paper_lifecycle_replay import (
    PaperLifecycleReplay,
    ReplayEntryIntent,
    ReplayMarketConditions,
)


def _lifecycle_book():
    base = 1_700_000_000_000
    return HistoricalCandleBook({
        "BTCUSDT": {
            "5m": [
                _row(base, base + 299_998, opening=100, high=101, low=99, close=100.5),
                _row(base + 300_000, base + 599_998, opening=100, high=101, low=99, close=100.5),
                _row(base + 600_000, base + 899_998, opening=94, high=96, low=93, close=94.5),
            ]
        }
    })


def _lifecycle_intent(*, score=65.0, volume=1_000_000.0):
    base = 1_700_000_000_000
    return ReplayEntryIntent(
        decision_time_ms=base + 299_999,
        execution_time_ms=base + 300_000,
        symbol="BTCUSDT",
        trade_mode="SCALP",
        score=score,
        stop_loss=95.0,
        decision_snapshot_captured_at_ms=base + 299_999,
        market=ReplayMarketConditions(
            atr=2.0,
            quote_volume_usdt=volume,
            spread_percent=0.1,
            ema100=99.0,
            volatility=0.0,
        ),
        strategy_snapshot={"signal": "BUY", "scalp_score": score, "trade_mode": "SCALP"},
    )


def test_full_replay_uses_real_trade_manager_and_paper_adapter_for_gap_stop():
    observed = []

    def authorize(candidate, historical_view):
        assert not hasattr(candidate, "market")
        assert not hasattr(candidate, "execution_time_ms")
        rows = historical_view.get(candidate.symbol, "5m")
        observed.append((historical_view.decision_time_ms, [row.close_time_ms for row in rows]))
        return {"allowed": True, "reason": "fixture_entry_authorized"}

    book = _lifecycle_book()
    bars = book.get("BTCUSDT", "5m")
    close_conditions = {
        ("BTCUSDT", bars[1].close_time_ms): ReplayMarketConditions(
            atr=2.0, quote_volume_usdt=1_000_000.0, spread_percent=0.1,
            ema100=99.0, volatility=0.0,
        ),
        ("BTCUSDT", bars[2].close_time_ms): ReplayMarketConditions(
            atr=2.0, quote_volume_usdt=1_000_000.0, spread_percent=0.1,
            ema100=99.0, volatility=0.0,
        ),
    }
    replay = PaperLifecycleReplay(
        book,
        venue="BYBIT",
        entry_authorizer=authorize,
        fee_rate=0.001,
        slippage_rate=0.0005,
        market_conditions=close_conditions,
    )
    report = replay.run([_lifecycle_intent()])

    opened = next(event for event in report["events"] if event["event"] == "POSITION_OPENED")
    closed = next(event for event in report["events"] if event["event"] == "POSITION_CLOSED")
    position = report["positions"][0]

    assert observed == [
        (1_700_000_299_999, [1_700_000_299_998])
    ]
    assert report["venue"] == "BYBIT"
    assert report["execution_profile"] == "PAPER_ONLY"
    assert report["entry_thresholds"] == {"SCALP": 65.0, "SWING": 80.0}
    assert report["closed_trades"] == 1
    assert report["open_positions"] == 0
    assert opened["reference_price"] == pytest.approx(100.0)
    assert opened["fill_price"] == pytest.approx(100.1)
    assert closed["reason"] == "STOP_LOSS"
    assert closed["reference_price"] == pytest.approx(94.0)
    assert closed["fill_price"] == pytest.approx(93.906)
    assert closed["gap_through_stop"] is True
    assert report["gap_through_stop_exits"] == 1
    assert report["market_context_carry_forward_count"] == 0
    assert position["status"] == "CLOSED"
    assert position["fees"] > 0
    assert position["realized_net_pnl"] < 0
    assert report["realized_net_pnl"] == pytest.approx(position["realized_net_pnl"])
    assert report["realized_fees"] == pytest.approx(position["fees"])
    assert replay.adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(0.0)


def test_full_replay_keeps_scalp_threshold_fixed_and_rejects_score_below_65():
    called = []
    replay = PaperLifecycleReplay(
        _lifecycle_book(),
        venue="MAIN",
        entry_authorizer=lambda intent, view: called.append(intent.symbol) or True,
    )
    report = replay.run([_lifecycle_intent(score=64.99)])

    assert called == []
    assert report["closed_trades"] == 0
    assert report["open_positions"] == 0
    assert report["cash"] == pytest.approx(1000.0)
    assert any(
        event.get("reason") == "SCORE_BELOW_FIXED_LANE_THRESHOLD"
        for event in report["events"]
    )


def test_full_replay_part6_risk_gate_still_rejects_insufficient_quote_volume():
    replay = PaperLifecycleReplay(
        _lifecycle_book(),
        venue="OKX",
        entry_authorizer=lambda intent, view: True,
    )
    report = replay.run([_lifecycle_intent(volume=100.0)])

    assert report["closed_trades"] == 0
    assert report["open_positions"] == 0
    rejection = next(
        event for event in report["events"]
        if event["event"] == "ENTRY_RISK_OR_EXECUTION_REJECTED"
    )
    assert rejection["reason"] == "INVALID_MARKET_DATA"
    assert replay.adapter.balance.assets == {}


def test_replay_refuses_to_run_without_an_explicit_entry_authorizer():
    with pytest.raises(ValueError, match="entry_authorizer is required"):
        PaperLifecycleReplay(_lifecycle_book(), venue="MAIN", entry_authorizer=None)


def test_replay_intent_requires_execution_after_decision_and_valid_lane():
    with pytest.raises(ReplayDataError, match="later than"):
        ReplayEntryIntent(
            decision_time_ms=1000,
            execution_time_ms=1000,
            symbol="BTCUSDT",
            trade_mode="SCALP",
            score=65,
            stop_loss=95,
            decision_snapshot_captured_at_ms=1000,
            market=ReplayMarketConditions(atr=2, quote_volume_usdt=1_000_000),
        )
    with pytest.raises(ReplayDataError, match="SCALP or SWING"):
        ReplayEntryIntent(
            decision_time_ms=1000,
            execution_time_ms=1001,
            symbol="BTCUSDT",
            trade_mode="UNKNOWN",
            score=65,
            stop_loss=95,
            decision_snapshot_captured_at_ms=1000,
            market=ReplayMarketConditions(atr=2, quote_volume_usdt=1_000_000),
        )


def test_replay_intent_rejects_a_decision_snapshot_captured_in_the_future():
    with pytest.raises(ReplayDataError, match="cannot be captured after"):
        ReplayEntryIntent(
            decision_time_ms=1000,
            execution_time_ms=1001,
            symbol="BTCUSDT",
            trade_mode="SCALP",
            score=65,
            stop_loss=95,
            decision_snapshot_captured_at_ms=1002,
            market=ReplayMarketConditions(atr=2, quote_volume_usdt=1_000_000),
        )


def test_full_replay_rejects_duplicate_authorization_identity_before_running():
    intent = _lifecycle_intent()
    replay = PaperLifecycleReplay(
        _lifecycle_book(),
        venue="MAIN",
        entry_authorizer=lambda candidate, view: True,
    )
    with pytest.raises(ReplayDataError, match="duplicate symbol/execution-time/trade-mode"):
        replay.run([intent, intent])
    assert replay.adapter.balance.cash == pytest.approx(1000.0)
    assert replay.adapter.balance.assets == {}


def test_full_replay_applies_active_paper_profit_protection_before_part8_exit():
    base = 1_700_000_000_000
    book = HistoricalCandleBook({
        "BTCUSDT": {
            "5m": [
                _row(base, base + 299_998, opening=100, high=101, low=99, close=100.5),
                _row(
                    base + 300_000,
                    base + 599_998,
                    opening=100,
                    high=102.0,
                    low=99.0,
                    close=101.2,
                ),
                _row(
                    base + 600_000,
                    base + 899_998,
                    opening=101.2,
                    high=101.5,
                    low=100.9,
                    close=101.3,
                ),
            ]
        }
    })
    market = ReplayMarketConditions(
        atr=2.0,
        quote_volume_usdt=1_000_000.0,
        spread_percent=0.1,
        ema100=99.0,
        volatility=0.0,
    )
    bars = book.get("BTCUSDT", "5m")
    replay = PaperLifecycleReplay(
        book,
        venue="MAIN",
        entry_authorizer=lambda candidate, view: True,
        fee_rate=0.001,
        slippage_rate=0.0005,
        market_conditions={
            ("BTCUSDT", bars[1].close_time_ms): market,
            ("BTCUSDT", bars[2].close_time_ms): market,
        },
    )

    report = replay.run([_lifecycle_intent()])

    closed = next(event for event in report["events"] if event["event"] == "POSITION_CLOSED")
    position = report["positions"][0]
    assert report["closed_trades"] == 1
    assert closed["reason"] == "TRAILING_STOP"
    assert closed["fill_price"] < closed["reference_price"]
    assert position["status"] == "CLOSED"
    archived = replay.runtime.repository.get(position["position_id"])
    assert archived.exit_metadata["paper_profit_protection"] is True
    assert archived.exit_metadata["paper_profit_protection_detail"]["triggered"] is True
    assert archived.realized_pnl > 0


def test_replay_actual_outcome_comparison_uses_only_explicit_paper_position_ids():
    replay_report = {
        "positions": [
            {
                "position_id": "REPLAY-1",
                "reference_position_id": "PAPER-101",
                "symbol": "BTCUSDT",
                "trade_mode": "SCALP",
                "status": "CLOSED",
                "realized_net_pnl": -1.25,
                "fees": 0.20,
                "exit_reason": "STOP_LOSS",
            },
            {
                "position_id": "REPLAY-2",
                "reference_position_id": None,
                "symbol": "ETHUSDT",
                "trade_mode": "SWING",
                "status": "CLOSED",
                "realized_net_pnl": 2.0,
                "fees": 0.10,
            },
        ]
    }
    actual = [
        {
            "position_id": "PAPER-101",
            "symbol": "BTCUSDT",
            "trade_mode": "SCALP",
            "realized_pnl": -1.10,
            "total_fees": 0.18,
            "close_reason": "STOP_LOSS",
        },
        {
            "position_id": "PAPER-202",
            "symbol": "ETHUSDT",
            "realized_pnl": 2.50,
            "total_fees": 0.12,
        },
    ]

    comparison = compare_replay_to_actual_paper_outcomes(replay_report, actual)

    assert comparison["match_key"] == "EXPLICIT_PAPER_POSITION_ID"
    assert comparison["matched_count"] == 1
    assert comparison["replay_closed_without_reference_count"] == 1
    assert comparison["unmatched_actual_position_ids"] == ["PAPER-202"]
    assert comparison["matched_net_pnl_delta"] == pytest.approx(-0.15)
    assert comparison["matched_fee_delta"] == pytest.approx(0.02)
    assert comparison["matches"][0]["position_id"] == "PAPER-101"


def test_replay_actual_outcome_comparison_rejects_duplicate_or_missing_ids():
    with pytest.raises(ReplayDataError, match="no explicit position_id"):
        compare_replay_to_actual_paper_outcomes(
            {"positions": []},
            [{"realized_pnl": 1.0, "total_fees": 0.1}],
        )

    with pytest.raises(ReplayDataError, match="duplicate actual Paper position_id"):
        compare_replay_to_actual_paper_outcomes(
            {"positions": []},
            [
                {"position_id": "PAPER-1", "realized_pnl": 1.0, "total_fees": 0.1},
                {"position_id": "PAPER-1", "realized_pnl": 1.0, "total_fees": 0.1},
            ],
        )


def test_replay_intent_accepts_and_normalizes_an_explicit_actual_position_reference():
    intent = _lifecycle_intent()
    linked = ReplayEntryIntent(
        decision_time_ms=intent.decision_time_ms,
        execution_time_ms=intent.execution_time_ms,
        symbol=intent.symbol,
        trade_mode=intent.trade_mode,
        score=intent.score,
        stop_loss=intent.stop_loss,
        decision_snapshot_captured_at_ms=intent.decision_snapshot_captured_at_ms,
        market=intent.market,
        strategy_snapshot=intent.strategy_snapshot,
        reference_position_id=" PAPER-101 ",
    )
    assert linked.reference_position_id == "PAPER-101"


def test_replay_lifecycle_preserves_explicit_actual_position_reference_for_join():
    original = _lifecycle_intent()
    linked_intent = ReplayEntryIntent(
        decision_time_ms=original.decision_time_ms,
        execution_time_ms=original.execution_time_ms,
        symbol=original.symbol,
        trade_mode=original.trade_mode,
        score=original.score,
        stop_loss=original.stop_loss,
        decision_snapshot_captured_at_ms=original.decision_snapshot_captured_at_ms,
        market=original.market,
        strategy_snapshot=original.strategy_snapshot,
        reference_position_id="PAPER-HIST-778",
    )
    book = _lifecycle_book()
    bars = book.get("BTCUSDT", "5m")
    market = ReplayMarketConditions(
        atr=2,
        quote_volume_usdt=1_000_000,
        spread_percent=0.1,
        ema100=99,
    )
    replay = PaperLifecycleReplay(
        book,
        venue="MAIN",
        entry_authorizer=lambda candidate, view: True,
        market_conditions={
            ("BTCUSDT", bars[1].close_time_ms): market,
            ("BTCUSDT", bars[2].close_time_ms): market,
        },
    )
    report = replay.run([linked_intent])

    assert report["positions"][0]["reference_position_id"] == "PAPER-HIST-778"
    comparison = compare_replay_to_actual_paper_outcomes(
        report,
        [{
            "position_id": "PAPER-HIST-778",
            "realized_pnl": report["positions"][0]["realized_net_pnl"],
            "total_fees": report["positions"][0]["fees"],
        }],
    )
    assert comparison["matched_count"] == 1
    assert comparison["matched_net_pnl_delta"] == pytest.approx(0.0)


def test_historical_candidate_generator_uses_closed_bars_and_next_5m_open(monkeypatch):
    import dual_mode_strategy

    base = 1_700_000_000_000
    decision = base + 20 * 300_000
    intervals = {
        "5m": (20, 300_000),
        "15m": (100, 900_000),
        "1h": (30, 3_600_000),
        "4h": (30, 14_400_000),
    }
    data = {"BTCUSDT": {}}
    for timeframe, (count, interval_ms) in intervals.items():
        data["BTCUSDT"][timeframe] = [
            _row(
                decision - 1_000 - ((count - index) * interval_ms) + 1,
                decision - 1_000 - ((count - index - 1) * interval_ms),
                opening=100.0,
                high=102.0,
                low=99.0,
                close=100.0,
            )
            for index in range(count)
        ]
    next_bar = _row(
        decision + 1_000,
        decision + 300_999,
        opening=100.2,
        high=101.0,
        low=99.8,
        close=100.5,
    )
    data["BTCUSDT"]["5m"].append(next_bar)
    book = HistoricalCandleBook(data)
    seen = []

    def fake_score(symbol, ticker, candles_15m, candles_5m, candles_1h, candles_4h, **kwargs):
        seen.append((
            symbol,
            ticker["lastPrice"],
            [row["close_time"] for row in candles_5m],
            [row["close_time"] for row in candles_15m],
            [row["close_time"] for row in candles_1h],
            [row["close_time"] for row in candles_4h],
            kwargs.get("captured_at"),
        ))
        return {
            "trade_mode": "SCALP",
            "scalp_signal": "BUY",
            "swing_signal": "HOLD",
            "scalp_score": 70.0,
            "swing_score": 78.0,
            "atr": 2.0,
        }

    monkeypatch.setattr(dual_mode_strategy, "score_symbol", fake_score)
    decision_snapshot = ReplayDecisionSnapshot(
        symbol="BTCUSDT",
        decision_time_ms=decision,
        snapshot_captured_at_ms=decision - 500,
        price=100.0,
        bid=99.95,
        ask=100.05,
        quote_volume_usdt=1_000_000.0,
        spread_percent=0.1,
        market_data_source="BINANCE",
        market_data_alignment={
            "eligible": True,
            "execution_reference_source": "BINANCE",
        },
        market_breadth_snapshot={
            "captured_at_ms": decision - 500,
            "expected_symbols": ["BTCUSDT"],
            "strategies": {"BTCUSDT": {}},
            "btc_crashing": False,
        },
    )
    execution_conditions = ReplayMarketConditions(
        atr=2.0,
        quote_volume_usdt=1_000_000.0,
        spread_percent=0.1,
        ema100=99.0,
    )

    generated = generate_replay_entry_intents(
        book,
        venue="MAIN",
        decision_snapshots=[decision_snapshot],
        execution_market_conditions={
            ("BTCUSDT", decision + 1_000): execution_conditions,
        },
    )

    assert generated["counts"]["snapshots_seen"] == 1
    assert generated["counts"]["intents_created"] == 1
    assert len(generated["intents"]) == 1
    intent = generated["intents"][0]
    assert intent.trade_mode == "SCALP"
    assert intent.score == pytest.approx(70.0)
    assert intent.stop_loss == pytest.approx(96.0)
    assert intent.decision_time_ms == decision
    assert intent.execution_time_ms == decision + 1_000
    assert seen[0][0] == "BTCUSDT"
    assert seen[0][1] == pytest.approx(100.0)
    assert max(seen[0][2]) < decision
    assert max(seen[0][3]) < decision
    assert max(seen[0][4]) < decision
    assert max(seen[0][5]) < decision
    assert seen[0][6] == pytest.approx(decision / 1000.0)


def test_historical_candidate_generator_keeps_main_binance_source_isolated(monkeypatch):
    import dual_mode_strategy

    base = 1_700_000_000_000
    decision = base + 20 * 300_000
    book = HistoricalCandleBook({
        "BTCUSDT": {
            "5m": [_row(base, base + 299_998)],
            "15m": [_row(base, base + 899_998)],
            "1h": [_row(base, base + 3_599_998)],
            "4h": [_row(base, base + 14_399_998)],
        }
    })
    snapshot = ReplayDecisionSnapshot(
        symbol="BTCUSDT",
        decision_time_ms=decision,
        snapshot_captured_at_ms=decision - 500,
        price=100.0,
        bid=99.95,
        ask=100.05,
        quote_volume_usdt=1_000_000,
        spread_percent=0.1,
        market_data_source="BYBIT",
    )
    monkeypatch.setattr(
        dual_mode_strategy,
        "score_symbol",
        lambda *args: pytest.fail("strategy must not run for a mismatched market-data source"),
    )

    result = generate_replay_entry_intents(
        book,
        venue="MAIN",
        decision_snapshots=[snapshot],
        execution_market_conditions={},
    )

    assert result["intents"] == ()
    assert result["counts"]["source_mismatch"] == 1


def test_combined_replay_runner_reports_scan_rejections_without_opening_positions():
    base = 1_700_000_000_000
    book = HistoricalCandleBook({
        "BTCUSDT": {
            "5m": [_row(base, base + 299_998)],
        }
    })
    snapshot = ReplayDecisionSnapshot(
        symbol="BTCUSDT",
        decision_time_ms=base + 299_999,
        snapshot_captured_at_ms=base + 299_998,
        price=100.0,
        bid=99.95,
        ask=100.05,
        quote_volume_usdt=1_000_000.0,
        spread_percent=0.1,
        market_data_source="BYBIT",
    )

    report = run_historical_paper_replay(
        book,
        venue="MAIN",
        decision_snapshots=[snapshot],
        execution_market_conditions={},
        entry_authorizer=lambda candidate, view: True,
    )

    assert report["candidate_scan"]["snapshots_seen"] == 1
    assert report["candidate_scan"]["source_mismatch"] == 1
    assert report["candidate_scan"]["intents_created"] == 0
    assert report["closed_trades"] == 0
    assert report["open_positions"] == 0
    assert report["cash"] == pytest.approx(1000.0)


def test_break_even_stop_uses_protected_trigger_level_but_adverse_historical_fill():
    base = 1_700_000_000_000
    book = HistoricalCandleBook({
        "BTCUSDT": {
            "5m": [
                _row(base, base + 299_998, opening=100, high=101, low=99, close=100.5),
                _row(
                    base + 300_000,
                    base + 599_998,
                    opening=100,
                    high=103.0,
                    low=99.8,
                    close=103.0,
                ),
                _row(
                    base + 600_000,
                    base + 899_998,
                    opening=100.4,
                    high=100.5,
                    low=100.1,
                    close=100.2,
                ),
            ]
        }
    })
    bars = book.get("BTCUSDT", "5m")
    market = ReplayMarketConditions(
        atr=2.0,
        quote_volume_usdt=1_000_000.0,
        spread_percent=0.1,
        ema100=99.0,
    )
    replay = PaperLifecycleReplay(
        book,
        venue="MAIN",
        entry_authorizer=lambda candidate, view: True,
        fee_rate=0.001,
        slippage_rate=0.0005,
        market_conditions={
            ("BTCUSDT", bars[1].close_time_ms): market,
            ("BTCUSDT", bars[2].close_time_ms): market,
        },
    )

    report = replay.run([_lifecycle_intent()])

    closed = next(event for event in report["events"] if event["event"] == "POSITION_CLOSED")
    position = replay.runtime.repository.get(report["positions"][0]["position_id"])
    assert closed["reason"] == "BREAK_EVEN"
    assert position.metadata["break_even_activated"] is True
    assert position.metadata["replay_triggered_stop_level"] >= replay.runtime.facade.calculator.break_even_price(position)
    assert position.exit_metadata["replay_exit_fill"]["fill_price"] < position.exit_metadata["replay_exit_fill"]["reference_price"]
    assert position.status.name == "CLOSED"
    assert replay.adapter.balance.assets.get("BTCUSDT", 0.0) == pytest.approx(0.0)


def test_combined_runner_uses_distinct_open_execution_and_bar_close_contexts(monkeypatch):
    import dual_mode_strategy

    base = 1_700_000_000_000
    decision = base + 60 * 300_000
    counts = {"5m": 20, "15m": 100, "1h": 30, "4h": 30}
    intervals = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
    history = {"BTCUSDT": {}}
    for timeframe, count in counts.items():
        interval = intervals[timeframe]
        history["BTCUSDT"][timeframe] = []
        for index in range(count):
            close_time = decision - 1 - ((count - index - 1) * interval)
            open_time = close_time - interval + 1
            history["BTCUSDT"][timeframe].append(
                _row(
                    open_time,
                    close_time,
                    opening=100.0,
                    high=100.2,
                    low=99.8,
                    close=100.0,
                )
            )

    next_bar = _row(
        decision + 1,
        decision + 300_000,
        opening=100.0,
        high=100.2,
        low=99.8,
        close=100.0,
    )
    history["BTCUSDT"]["5m"].append(next_bar)
    book = HistoricalCandleBook(history)

    def fake_score(symbol, ticker, candles_15m, candles_5m, candles_1h, candles_4h, **kwargs):
        return {
            "symbol": symbol,
            "price": ticker["lastPrice"],
            "atr": 2.0,
            "trade_mode": "SCALP",
            "scalp_signal": "BUY",
            "swing_signal": "HOLD",
            "scalp_score": 70.0,
            "swing_score": 40.0,
        }

    monkeypatch.setattr(dual_mode_strategy, "score_symbol", fake_score)
    snapshot = ReplayDecisionSnapshot(
        symbol="BTCUSDT",
        decision_time_ms=decision,
        snapshot_captured_at_ms=decision - 100,
        price=100.0,
        bid=99.95,
        ask=100.05,
        quote_volume_usdt=2_000_000.0,
        spread_percent=0.1,
        market_data_source="BINANCE",
        market_data_alignment={
            "eligible": True,
            "execution_reference_source": "BINANCE",
        },
    )
    execution_context = ReplayMarketConditions(
        atr=2.0,
        quote_volume_usdt=2_000_000.0,
        spread_percent=0.1,
        ema100=99.0,
    )
    close_context = ReplayMarketConditions(
        atr=1.6,
        quote_volume_usdt=1_500_000.0,
        spread_percent=0.08,
        ema100=99.5,
    )

    report = run_historical_paper_replay(
        book,
        venue="MAIN",
        decision_snapshots=[snapshot],
        execution_market_conditions={
            ("BTCUSDT", decision + 1): execution_context,
        },
        bar_market_conditions={
            ("BTCUSDT", decision + 300_000): close_context,
        },
        entry_authorizer=lambda candidate, view: True,
    )

    assert report["candidate_scan"]["intents_created"] == 1
    assert report["open_positions"] == 1
    assert report["closed_trades"] == 0
    assert report["market_context_carry_forward_count"] == 0
    position = report["positions"][0]
    assert position["status"] in {"OPEN", "HOLD"}
    assert report["cash"] < 1000.0


def test_candidate_generator_uses_main_four_bar_5m_minimum_not_hosted_twenty():
    import dual_mode_strategy

    base = 1_700_100_000_000
    decision = base + 14_400_000
    intervals = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
    counts = {"5m": 4, "15m": 100, "1h": 30, "4h": 30}
    history = {"BTCUSDT": {}}
    for timeframe, count in counts.items():
        interval = intervals[timeframe]
        history["BTCUSDT"][timeframe] = [
            _row(
                decision - ((count - index) * interval),
                decision - 1 - ((count - index - 1) * interval),
                opening=100.0,
                high=100.5,
                low=99.5,
                close=100.0,
            )
            for index in range(count)
        ]
    next_open = decision + 1
    history["BTCUSDT"]["5m"].append(
        _row(next_open, next_open + 299_999, opening=100.0, high=101.0, low=99.0, close=100.5)
    )
    book = HistoricalCandleBook(history)
    seen = []

    def fake_score(symbol, ticker, c15, c5, c1h, c4h, **kwargs):
        seen.append({"5m": len(c5), "captured_at": kwargs.get("captured_at")})
        return {
            "trade_mode": "SCALP",
            "scalp_signal": "BUY",
            "swing_signal": "HOLD",
            "scalp_score": 70.0,
            "swing_score": 30.0,
            "atr": 1.0,
        }

    dual_mode_strategy = __import__("dual_mode_strategy")
    old = dual_mode_strategy.score_symbol
    dual_mode_strategy.score_symbol = fake_score
    snapshot = ReplayDecisionSnapshot(
        symbol="BTCUSDT",
        decision_time_ms=decision,
        snapshot_captured_at_ms=decision - 100,
        price=100.0,
        bid=99.95,
        ask=100.05,
        quote_volume_usdt=1_000_000.0,
        spread_percent=0.1,
        market_data_source="BINANCE",
        market_data_alignment={
            "eligible": True,
            "execution_reference_source": "BINANCE",
        },
    )
    conditions = ReplayMarketConditions(
        atr=1.0,
        quote_volume_usdt=1_000_000.0,
        spread_percent=0.1,
        ema100=99.0,
    )
    try:
        main = generate_replay_entry_intents(
            book,
            venue="MAIN",
            decision_snapshots=[snapshot],
            execution_market_conditions={("BTCUSDT", next_open): conditions},
        )
        assert main["counts"]["insufficient_history"] == 0
        assert main["counts"]["intents_created"] == 1
        assert seen[0]["5m"] == 4
        assert seen[0]["captured_at"] == pytest.approx(decision / 1000.0)

        hosted = generate_replay_entry_intents(
            book,
            venue="BYBIT",
            decision_snapshots=[
                ReplayDecisionSnapshot(
                    symbol="BTCUSDT",
                    decision_time_ms=decision,
                    snapshot_captured_at_ms=decision - 100,
                    price=100.0,
                    bid=99.95,
                    ask=100.05,
                    quote_volume_usdt=1_000_000.0,
                    spread_percent=0.1,
                    market_data_source="BYBIT",
                )
            ],
            execution_market_conditions={("BTCUSDT", next_open): conditions},
        )
        assert hosted["counts"]["insufficient_history"] == 1
        assert hosted["counts"]["intents_created"] == 0
    finally:
        dual_mode_strategy.score_symbol = old
