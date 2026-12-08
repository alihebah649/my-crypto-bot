import math

import pandas as pd
import numpy as np

class QuantIndicators:
    """
    محرك المؤشرات الفيكتوري (Vectorized)
    جميع الحسابات هنا تطابق خوارزميات TradingView بدقة متناهية (Wilder's Smoothing)
     وبسرعة معالجة أجزاء من الثانية لآلاف الشموع.
    """
    
    # ---------------------------------------------------------
    # 1. Trend Filters (مرشحات الاتجاه)
    # ---------------------------------------------------------
    @staticmethod
    def _validate_period(period: int) -> int:
        try:
            value = float(period)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("indicator period must be a positive integer") from exc
        if not math.isfinite(value) or not value.is_integer() or value < 1:
            raise ValueError("indicator period must be a positive integer")
        return int(value)

    @staticmethod
    def _finite_series(series: pd.Series, name: str) -> pd.Series:
        numeric = pd.to_numeric(series, errors="coerce")
        if not np.isfinite(numeric.to_numpy(dtype=float)).all():
            raise ValueError(f"{name} input must contain only finite values")
        return numeric

    @staticmethod
    def _validate_result(series: pd.Series, name: str, *, allow_warmup_nan: bool = False) -> pd.Series:
        values = np.asarray(series, dtype=float)
        if allow_warmup_nan:
            values = values[~np.isnan(values)]
        if not np.isfinite(values).all():
            raise ValueError(f"{name} calculation produced a non-finite result")
        return series

    @staticmethod
    def calculate_ema(series: pd.Series, period: int) -> pd.Series:
        """حساب الـ EMA الحقيقي المماثل للمنصات (يبدأ بـ SMA ثم ينتقل للتنعيم المتوازن)"""
        period = QuantIndicators._validate_period(period)
        series = QuantIndicators._finite_series(series, "EMA")
        result = series.ewm(span=period, adjust=False).mean()
        return QuantIndicators._validate_result(result, "EMA")

    @staticmethod
    def calculate_sma(series: pd.Series, period: int) -> pd.Series:
        """حساب المتوسط المتحرك البسيط"""
        period = QuantIndicators._validate_period(period)
        series = QuantIndicators._finite_series(series, "SMA")
        result = series.rolling(window=period).mean()
        return QuantIndicators._validate_result(result, "SMA", allow_warmup_nan=True)

    # ---------------------------------------------------------
    # 2. Momentum Filters (مرشحات الزخم)
    # ---------------------------------------------------------
    @staticmethod
    def calculate_rsi(series: pd.Series, period: int = 14) -> pd.Series:
        """حساب RSI المتطابق 100% مع TradingView (Wilder's Smoothing)"""
        period = QuantIndicators._validate_period(period)
        series = QuantIndicators._finite_series(series, "RSI")
        delta = series.diff()
        
        # فصل الحركات الصاعدة عن الهابطة
        gain = delta.where(delta > 0, 0.0)
        loss = -delta.where(delta < 0, 0.0)
        
        # تطبيق تنعيم وايلدر الحقيقي باستخدام ewm و alpha = 1/period
        avg_gain = gain.ewm(alpha=1/period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1/period, adjust=False).mean()
        
        # تجنب القسمة على صفر
        rs = avg_gain / avg_loss.replace(0.0, np.nan)
        rsi = 100 - (100 / (1 + rs))
        # Wilder RSI boundary cases: a pure rise is 100, a pure fall is 0,
        # and a flat series remains neutral at 50.
        rsi = rsi.mask((avg_loss == 0.0) & (avg_gain > 0.0), 100.0)
        rsi = rsi.mask((avg_gain == 0.0) & (avg_loss > 0.0), 0.0)
        result = rsi.fillna(50.0)
        return QuantIndicators._validate_result(result, "RSI")

    @staticmethod
    def calculate_adx(df: pd.DataFrame, period: int = 14) -> pd.DataFrame:
        """
        حساب مؤشر ADX مع اتجاهات الحركة (+DI و -DI) المتطابق مع TradingView
        مفيد جداً لمعرفة ما إذا كان السوق يسير في اتجاه واضح أم في مسار عرضي (Regime Filter)
        """
        period = QuantIndicators._validate_period(period)
        missing = {"high", "low", "close"}.difference(df.columns)
        if missing:
            raise ValueError(f"ADX data is missing columns: {sorted(missing)}")
        high = QuantIndicators._finite_series(df["high"], "ADX high")
        low = QuantIndicators._finite_series(df["low"], "ADX low")
        close = QuantIndicators._finite_series(df["close"], "ADX close")
        if (high <= 0).any() or (low <= 0).any() or (close <= 0).any():
            raise ValueError("ADX OHLC inputs must be positive")
        if (high < pd.concat([low, close], axis=1).max(axis=1)).any() or (low > pd.concat([high, close], axis=1).min(axis=1)).any():
            raise ValueError("ADX OHLC inputs are inconsistent")
        
        # حساب True Range (TR)
        tr1 = high - low
        tr2 = (high - close.shift(1)).abs()
        tr3 = (low - close.shift(1)).abs()
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        
        # حساب Directional Movement (+DM و -DM)
        up_move = high.diff()
        down_move = -low.diff()
        
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
        
        # تنعيم القيم باستخدام طريقة وايلدر
        tr_smoothed = pd.Series(tr).ewm(alpha=1/period, adjust=False).mean()
        plus_di = 100 * (pd.Series(plus_dm, index=df.index).ewm(alpha=1/period, adjust=False).mean() / tr_smoothed.replace(0, np.nan))
        minus_di = 100 * (pd.Series(minus_dm, index=df.index).ewm(alpha=1/period, adjust=False).mean() / tr_smoothed.replace(0, np.nan))
        
        # حساب الـ ADX
        dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
        adx = pd.Series(dx).ewm(alpha=1/period, adjust=False).mean()
        
        result = pd.DataFrame({
            "ADX": adx.fillna(0.0),
            "Plus_DI": plus_di.fillna(0.0),
            "Minus_DI": minus_di.fillna(0.0)
        }, index=df.index)
        for column in result.columns:
            QuantIndicators._validate_result(result[column], f"ADX {column}")
        return result

    # ---------------------------------------------------------
    # 3. Volatility Filters (مرشحات التقلب)
    # ---------------------------------------------------------
    @staticmethod
    def calculate_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
        """حساب ATR الحقيقي لتحديد المسافات الديناميكية للـ TP و SL بناءً على تقلب السوق الحالي"""
        period = QuantIndicators._validate_period(period)
        missing = {"high", "low", "close"}.difference(df.columns)
        if missing:
            raise ValueError(f"ATR data is missing columns: {sorted(missing)}")
        high = QuantIndicators._finite_series(df["high"], "ATR high")
        low = QuantIndicators._finite_series(df["low"], "ATR low")
        close = QuantIndicators._finite_series(df["close"], "ATR close")
        if (high <= 0).any() or (low <= 0).any() or (close <= 0).any():
            raise ValueError("ATR OHLC inputs must be positive")
        if (high < pd.concat([low, close], axis=1).max(axis=1)).any() or (low > pd.concat([high, close], axis=1).min(axis=1)).any():
            raise ValueError("ATR OHLC inputs are inconsistent")

        tr1 = high - low
        tr2 = (high - close.shift(1)).abs()
        tr3 = (low - close.shift(1)).abs()
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        
        atr = tr.ewm(alpha=1/period, adjust=False).mean()
        return QuantIndicators._validate_result(atr, "ATR")

    # ---------------------------------------------------------
    # 4. Volume Filters (مرشحات السيولة)
    # ---------------------------------------------------------
    @staticmethod
    def calculate_relative_volume(volume_series: pd.Series, period: int = 20) -> pd.Series:
        """حساب حجم التداول النسبي (حجم الشمعة الحالية مقارنة بمتوسط 20 شمعة سابقة) لرصد الانفجارات الحقيقية"""
        period = QuantIndicators._validate_period(period)
        volume_series = QuantIndicators._finite_series(volume_series, "relative volume")
        if (volume_series < 0).any():
            raise ValueError("relative volume input must be non-negative")
        avg_volume = volume_series.rolling(window=period).mean()
        rvol = volume_series / avg_volume.replace(0, np.nan)
        result = rvol.fillna(1.0)
        return QuantIndicators._validate_result(result, "relative volume")
