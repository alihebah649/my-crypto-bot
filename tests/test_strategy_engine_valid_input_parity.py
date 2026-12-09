"""Valid-data decision parity contract for StrategyEngine guards."""
import pandas as pd

from core.models import TradeSignal, TradeType
from core.strategy_engine import StrategyEngine


def _frame(**overrides):
    values = {
        "trend_strength": 4,
        "momentum_score": 4,
        "atr": 1.0,
        "ema20": 110.0,
        "ema50": 105.0,
        "ema200": 100.0,
        "adx": 45.0,
        "relative_volume": 2.2,
        "roc": 1.0,
        "macd_hist": 1.0,
        "rsi": 60.0,
        "stochastic_rsi": 60.0,
        "supertrend_trend": True,
    }
    values.update(overrides)
    return pd.DataFrame([values])


def test_valid_market_inputs_keep_legacy_strategy_decision_and_risk_levels():
    engine = StrategyEngine(minimum_confidence=70, btc_bear_threshold=90)
    indicators = _frame()
    btc = _frame(ema50=101.0, ema200=99.0, adx=30.0)
    fast = _frame(ema20=110.0, ema50=105.0)
    slow = _frame(ema20=108.0, ema50=103.0)

    decision = engine.evaluate(
        indicators=indicators,
        btc_indicators=btc,
        fast_tf=fast,
        slow_tf=slow,
        entry_price=100.0,
    )

    # Legacy scoring: smart filter 100 + MTF 20 + trend 10 + momentum 10
    # + ADX 10 + volume 10 + SuperTrend 5 = 165.
    assert decision.signal is TradeSignal.BUY
    assert decision.score == 165
    assert decision.confidence == 100.0
    assert decision.trade_type is TradeType.SCALPING_SWING
    assert decision.stop_loss == 98.0
    assert decision.take_profit == 108.0
    assert decision.reason == (
        "TREND|MOMENTUM|ADX|VOLUME|ROC|MACD|RSI|STOCH_RSI|SUPERTREND|"
        "STRONG_TREND|STRONG_MOMENTUM|ADX40|HIGH_VOLUME"
    )
