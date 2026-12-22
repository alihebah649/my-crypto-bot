import math

import pandas as pd
import numpy as np
from analytics.indicators import QuantIndicators

class QuantBacktestEngine:
    """
    محرك المحاكاة عالي السرعة (NumPy-Accelerated)
    يقوم بمحاكاة التنفيذ الصارم لمنع تداخل الصفقات، حساب الرسوم والانزلاق السعري،
    واستخراج المقاييس الإحصائية المتقدمة للسلة بالكامل.
    """
    def __init__(self, fee_rate=0.001, slippage_rate=0.0005):
        try:
            fee = float(fee_rate)
            slippage = float(slippage_rate)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("fee_rate and slippage_rate must be finite") from exc
        if (
            not math.isfinite(fee) or not 0.0 <= fee < 1.0
            or not math.isfinite(slippage) or not 0.0 <= slippage < 1.0
        ):
            raise ValueError("fee_rate and slippage_rate must be finite and in [0, 1)")
        self.fee_rate = fee
        self.slippage_rate = slippage

    def simulate_asset_trades(self, df: pd.DataFrame, params: dict) -> list:
        """
        محاكاة الصفقات لعملة واحدة بسرعة فائقة عبر تحويل البيانات إلى مصفوفات NumPy
        الاستراتيجية الافتراضية للتجربة: Trend Filter (EMA) + Momentum Pullback (RSI)
        """
        if not isinstance(df, pd.DataFrame) or df.empty:
            return []
        if not isinstance(params, dict):
            raise TypeError("params must be a dictionary")
        required_columns = {"timestamp", "close", "high", "low"}
        missing = required_columns.difference(df.columns)
        if missing:
            raise ValueError(f"Backtest data is missing columns: {sorted(missing)}")
        try:
            ema_period = float(params["ema_period"])
            rsi_period = float(params["rsi_period"])
            rsi_lower = float(params["rsi_lower"])
            tp_pct = float(params["tp_pct"])
            sl_pct = float(params["sl_pct"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Backtest parameters must be finite numeric values") from exc
        if (
            not math.isfinite(ema_period) or not ema_period.is_integer() or ema_period < 1
            or not math.isfinite(rsi_period) or not rsi_period.is_integer() or rsi_period < 1
            or not math.isfinite(rsi_lower) or not 0.0 <= rsi_lower <= 100.0
            or not math.isfinite(tp_pct) or not 0.0 < tp_pct < 100.0
            or not math.isfinite(sl_pct) or not 0.0 < sl_pct < 100.0
        ):
            raise ValueError("Backtest parameters are outside valid finite ranges")
        df = df.copy()
        for column in ("close", "high", "low"):
            df[column] = pd.to_numeric(df[column], errors="coerce")
        ohlc = df[["close", "high", "low"]].to_numpy(dtype=float)
        if not np.isfinite(ohlc).all() or (ohlc <= 0).any():
            raise ValueError("Backtest OHLC data must be finite and positive")
        if (
            (df["high"] < df[["close", "low"]].max(axis=1)).any()
            or (df["low"] > df[["close", "high"]].min(axis=1)).any()
        ):
            raise ValueError("Backtest OHLC data is inconsistent")
        if df["timestamp"].isna().any():
            raise ValueError("Backtest timestamps must not be missing")
        # 1. توليد المؤشرات الفيكتورية
        df["ema"] = QuantIndicators.calculate_ema(df["close"], int(ema_period))
        df["rsi"] = QuantIndicators.calculate_rsi(df["close"], int(rsi_period))
        
        # 2. تحويل الأعمدة إلى مصفوفات نيمباي لتسريع المعالجة 100 ضعف
        close = df["close"].to_numpy()
        high = df["high"].to_numpy()
        low = df["low"].to_numpy()
        ema = df["ema"].to_numpy()
        rsi = df["rsi"].to_numpy()
        if not np.isfinite(ema).all() or not np.isfinite(rsi).all():
            raise ValueError("Backtest indicator outputs must be finite")
        timestamps = df["timestamp"].to_numpy()
        
        n = len(df)
        trades = []
        
        tp_pct = tp_pct / 100.0
        sl_pct = sl_pct / 100.0
        
        i = 1
        while i < n:
            # شرط الدخول (الشراء): السعر فوق المتوسط (اتجاه صاعد) + الزخم في منطقة تشبع بيعي (تراجع)
            if close[i] > ema[i] and rsi[i] <= rsi_lower:
                entry_idx = i
                # السعر الحقيقي للدخول مع إضافة الانزلاق السعري
                entry_price = close[i] * (1.0 + self.slippage_rate)
                
                # حساب مستويات الخروج بدقة
                tp_price = entry_price * (1.0 + tp_pct)
                sl_price = entry_price * (1.0 - sl_pct)
                if not all(math.isfinite(value) and value > 0 for value in (
                    entry_price, tp_price, sl_price
                )):
                    raise ValueError("Backtest entry and target prices overflowed")
                
                exit_idx = n - 1
                # End-of-data exits are SELL fills too; apply adverse sell-side
                # slippage consistently with stop-loss and take-profit exits.
                exit_price = close[-1] * (1.0 - self.slippage_rate)
                exit_reason = "End of Data"
                
                # البحث عن أول شمعة تضرب الهدف أو الوقف
                for j in range(i + 1, n):
                    # خروج محافظ: نتحقق من ضرب الوقف أولاً
                    if low[j] <= sl_price:
                        exit_idx = j
                        exit_price = sl_price * (1.0 - self.slippage_rate) # خصم الانزلاق عند الخروج
                        exit_reason = "Stop Loss"
                        break
                    elif high[j] >= tp_price:
                        exit_idx = j
                        exit_price = tp_price * (1.0 - self.slippage_rate)
                        exit_reason = "Take Profit"
                        break
                
                # حساب العائد الإجمالي والصافي بعد خصم الرسوم (دخول وخروج)
                gross_return = (exit_price - entry_price) / entry_price
                # Fees are charged on the actual quote notional of each fill.
                # Express both amounts relative to entry notional so they can be
                # subtracted from the trade return without assuming equal notionals.
                entry_fee_return = self.fee_rate
                exit_fee_return = (exit_price * self.fee_rate) / entry_price
                net_return = gross_return - entry_fee_return - exit_fee_return
                if not all(math.isfinite(value) for value in (
                    gross_return, entry_fee_return, exit_fee_return, net_return,
                )):
                    raise ValueError("Backtest return calculation overflowed")
                
                duration = exit_idx - entry_idx
                
                trades.append({
                    "entry_time": timestamps[entry_idx],
                    "exit_time": timestamps[exit_idx],
                    "entry_price": entry_price,
                    "exit_price": exit_price,
                    "gross_return": gross_return,
                    "entry_fee_return": entry_fee_return,
                    "exit_fee_return": exit_fee_return,
                    "return": net_return,
                    "reason": exit_reason,
                    "duration": duration
                })
                
                # منع تداخل الصفقات الحتمي: القفز فوراً إلى الشمعة التي تلي شمعة الخروج
                i = exit_idx + 1
            else:
                i += 1
                
        return trades

    def calculate_advanced_metrics(self, trades: list) -> dict:
        """حساب المقاييس الإحصائية الكوانتية الشاملة بناءً على قائمة الصفقات المنفذة"""
        if not trades:
            return {"status": "REJECTED_NO_TRADES", "score": 0.0}
            
        try:
            returns = np.asarray([float(t["return"]) for t in trades], dtype=float)
            durations = np.asarray([float(t["duration"]) for t in trades], dtype=float)
        except (KeyError, TypeError, ValueError, OverflowError):
            return {"status": "REJECTED_INVALID_TRADE_DATA", "score": 0.0}
        if (
            not np.isfinite(returns).all()
            or not np.isfinite(durations).all()
            or (returns <= -1.0).any()
            or (durations < 0.0).any()
        ):
            return {"status": "REJECTED_INVALID_TRADE_DATA", "score": 0.0}
        
        total_trades = len(trades)
        win_trades = returns[returns > 0]
        loss_trades = returns[returns <= 0]
        
        win_rate = len(win_trades) / total_trades if total_trades > 0 else 0.0
        
        gross_profit = win_trades.sum() if len(win_trades) > 0 else 0.0
        gross_loss = abs(loss_trades.sum()) if len(loss_trades) > 0 else 0.0
        
        # حساب الـ Profit Factor الصارم
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else (gross_profit if gross_profit > 0 else 0.0)
        
        avg_trade = returns.mean() if total_trades > 0 else 0.0
        avg_duration = durations.mean() if total_trades > 0 else 0.0
        
        # حساب التوقع الرياضي (Expectancy): متوسط ما تكسبه أو تخسره في الصفقة الواحدة
        expectancy = (win_rate * win_trades.mean() if len(win_trades) > 0 else 0.0) + \
                     ((1.0 - win_rate) * loss_trades.mean() if len(loss_trades) > 0 else 0.0)
                     
        # حساب السحب الرأسمالي الأقصى (Max Drawdown) بدقة على منحنى رأس المال
        equity = np.cumprod(1.0 + returns)
        cum_max = np.maximum.accumulate(equity)
        if (
            not np.isfinite(equity).all()
            or not np.isfinite(cum_max).all()
            or (cum_max <= 0.0).any()
        ):
            return {"status": "REJECTED_INVALID_EQUITY_CURVE", "score": 0.0}
        drawdowns = (equity - cum_max) / cum_max
        if not np.isfinite(drawdowns).all():
            return {"status": "REJECTED_INVALID_EQUITY_CURVE", "score": 0.0}
        max_dd = abs(drawdowns.min()) * 100.0 if len(drawdowns) > 0 else 0.0
        
        # حساب Sharpe & Sortino Ratios (Trade-based)
        std_dev = returns.std(ddof=1) if len(returns) > 1 else 0.0
        sharpe_ratio = (avg_trade / std_dev * np.sqrt(total_trades)) if std_dev > 0 else 0.0
        
        downside_returns = returns[returns < 0]
        downside_std = downside_returns.std(ddof=1) if len(downside_returns) > 1 else std_dev
        sortino_ratio = (avg_trade / downside_std * np.sqrt(total_trades)) if downside_std > 0 else 0.0
        
        final_metrics = (
            win_rate, profit_factor, expectancy, max_dd, sharpe_ratio,
            sortino_ratio, avg_trade, avg_duration,
        )
        if not all(math.isfinite(float(value)) for value in final_metrics):
            return {"status": "REJECTED_INVALID_METRICS", "score": 0.0}

        return {
            "status": "SUCCESS",
            "total_trades": total_trades,
            "win_rate": round(win_rate * 100, 2),
            "profit_factor": round(profit_factor, 2),
            "expectancy": round(expectancy * 100, 4),
            "max_drawdown": round(max_dd, 2),
            "sharpe_ratio": round(sharpe_ratio, 2),
            "sortino_ratio": round(sortino_ratio, 2),
            "avg_trade_return": round(avg_trade * 100, 2),
            "avg_duration_hours": round(avg_duration, 1)
        }

    def evaluate_basket(self, basket_data: dict, params: dict) -> dict:
        """
        تشغيل المحاكاة على سلة الأصول بالكامل وحساب دالة التقييم المركبة (Multi-Objective Optimization Score)
        مصحوبة بالمتوسطات العامة لمنع انحياز الأصل المالي.
        """
        basket_metrics = {}
        all_metrics_list = []
        
        for asset, df in basket_data.items():
            trades = self.simulate_asset_trades(df, params)
            metrics = self.calculate_advanced_metrics(trades)
            
            if metrics["status"] == "SUCCESS":
                basket_metrics[asset] = metrics
                all_metrics_list.append(metrics)
            else:
                basket_metrics[asset] = {"total_trades": 0, "profit_factor": 0.0, "max_drawdown": 100.0, "sharpe_ratio": 0.0, "expectancy": -100}
        
        if not all_metrics_list:
            return {"basket_score": 0.0, "summary": "REJECTED_ALL_ASSETS"}
            
        # حساب المتوسطات للسلة
        avg_pf = np.mean([m["profit_factor"] for m in all_metrics_list])
        avg_exp = np.mean([m["expectancy"] for m in all_metrics_list])
        avg_mdd = np.mean([m["max_drawdown"] for m in all_metrics_list])
        avg_sharpe = np.mean([m["sharpe_ratio"] for m in all_metrics_list])
        total_basket_trades = sum([m["total_trades"] for m in all_metrics_list])
        
        # دالة التقييم الرياضية المركبة بعد معايرة القيم (Normalization) لمنع خداع الصفقات القليلة
        pf_norm = min(avg_pf / 3.0, 1.0)       # سقف ممتاز للـ Profit Factor عند 3.0
        exp_norm = min(max(avg_exp / 5.0, 0.0), 1.0) # سقف ممتاز للتوقع عند 5% لكل صفقة
        mdd_norm = max(1.0 - (avg_mdd / 25.0), 0.0)  # عقاب تصاعدي إذا تجاوز السحب الرأسمالي 25%
        sharpe_norm = min(max(avg_sharpe / 2.0, 0.0), 1.0) # سقف ممتاز لشارب عند 2.0
        trades_norm = min(total_basket_trades / 300, 1.0) # مكافأة تصاعدية لاستقرار الاستراتيجية حتى 300 صفقة
        
        # التوزيع المقترح للمقاييس: 40% ربحية، 25% توقع، 15% أمان من السحب، 10% جودة مخاطرة، 10% استقرار عددي
        basket_score = (0.40 * pf_norm) + (0.25 * exp_norm) + (0.15 * mdd_norm) + (0.10 * sharpe_norm) + (0.10 * trades_norm)
        
        return {
            "basket_score": round(basket_score * 100, 2),
            "avg_profit_factor": round(avg_pf, 2),
            "avg_expectancy_pct": round(avg_exp, 4),
            "avg_max_drawdown_pct": round(avg_mdd, 2),
            "avg_sharpe_ratio": round(avg_sharpe, 2),
            "total_basket_trades": total_basket_trades,
            "detailed_assets": basket_metrics
        }
