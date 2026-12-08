import math
import pandas as pd


class RollingCorrelationFilter:
    """
    فلتر يمنع فتح صفقات جديدة على أصول
    شديدة الارتباط مع صفقات مفتوحة بالفعل.
    """

    def __init__(
        self,
        window: int = 100,
        threshold: float = 0.75,
    ):
        try:
            normalized_window = int(window)
            normalized_threshold = float(threshold)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("correlation window and threshold must be valid") from exc
        if normalized_window <= 1 or normalized_window != window:
            raise ValueError("correlation window must be an integer greater than one")
        if not math.isfinite(normalized_threshold) or not -1.0 <= normalized_threshold <= 1.0:
            raise ValueError("correlation threshold must be finite and in [-1, 1]")
        self.window = normalized_window
        self.threshold = normalized_threshold

    # ---------------------------------------------------------

    def calculate_matrix(
        self,
        prices_df: pd.DataFrame,
    ) -> pd.DataFrame:
        """
        يحسب مصفوفة الارتباط اعتماداً على العوائد
        وليس الأسعار الخام.
        """

        if not isinstance(prices_df, pd.DataFrame) or prices_df.empty:
            raise ValueError("price history is unavailable")
        numeric = prices_df.apply(pd.to_numeric, errors="coerce")
        if not numeric.map(lambda column: column.map(math.isfinite).all()).all():
            raise ValueError("price history contains non-finite values")
        if (numeric <= 0).any().any():
            raise ValueError("price history must contain positive prices")
        returns = numeric.pct_change().dropna().tail(self.window)
        matrix = returns.corr()
        return matrix

    # ---------------------------------------------------------

    def is_allowed(
        self,
        symbol: str,
        open_symbols: list,
        correlation_matrix: pd.DataFrame,
    ):
        """
        يرجع:
            True إذا كانت العملة مسموحة.

            False إذا كان الارتباط مرتفعاً.
        """

        if not open_symbols:
            return True, "OK"

        if not isinstance(correlation_matrix, pd.DataFrame):
            return False, "CORRELATION_DATA_UNAVAILABLE"
        for other in open_symbols:
            if (
                symbol not in correlation_matrix.columns
                or other not in correlation_matrix.columns
            ):
                return False, f"CORRELATION_DATA_UNAVAILABLE: {symbol}/{other}"
            try:
                corr = float(correlation_matrix.loc[symbol, other])
            except (TypeError, ValueError, KeyError, OverflowError):
                return False, f"CORRELATION_DATA_UNAVAILABLE: {symbol}/{other}"
            if not math.isfinite(corr) or abs(corr) > 1.0:
                return False, f"CORRELATION_DATA_UNAVAILABLE: {symbol}/{other}"
            if corr >= self.threshold:
                return False, f"High Correlation ({corr:.2f}) with {other}"
        return True, "OK"

    # ---------------------------------------------------------

    def correlation_value(
        self,
        symbol_a,
        symbol_b,
        matrix,
    ):
        """
        إرجاع قيمة الارتباط فقط.
        """

        if (
            symbol_a not in matrix.columns
            or symbol_b not in matrix.columns
        ):
            return None

        try:
            value = float(matrix.loc[symbol_a, symbol_b])
        except (TypeError, ValueError, KeyError, OverflowError):
            return None
        if not math.isfinite(value) or abs(value) > 1.0:
            return None
        return value
