"""Paper/runtime correlation provider backed by the canonical market-data cache.

This module only translates existing closed-candle cache data into the scalar
correlation score already supported by Trade Manager Part 6. It does not
introduce a new threshold or strategy rule.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Callable, Iterable

import pandas as pd

from .models import PositionStatus
from .repository import PositionRepository


@dataclass(slots=True)
class KlineCorrelationProvider:
    repository: PositionRepository
    candle_loader: Callable[[str], Iterable[dict[str, Any]]]
    lookback_candles: int = 200
    minimum_observations: int = 30
    maximum_latest_candle_age_seconds: float = 330.0

    def __post_init__(self) -> None:
        try:
            lookback = int(self.lookback_candles)
            minimum = int(self.minimum_observations)
            maximum_age = float(self.maximum_latest_candle_age_seconds)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("correlation observation settings must be valid") from exc
        if lookback < 2 or minimum < 3 or not math.isfinite(maximum_age) or maximum_age <= 0:
            raise ValueError("correlation observation settings must be positive")
        self.lookback_candles = lookback
        self.minimum_observations = minimum
        self.maximum_latest_candle_age_seconds = maximum_age

    def get_score(self, symbol: str) -> float | None:
        target = str(symbol).upper()
        active_symbols = {
            str(position.symbol).upper()
            for position in self.repository.get_open_positions()
            if position.status in {
                PositionStatus.OPEN,
                PositionStatus.HOLD,
                PositionStatus.REVIEW_REQUIRED,
                PositionStatus.PARTIALLY_CLOSED,
            }
        }
        active_symbols.discard(target)
        if not active_symbols:
            return 0.0

        target_series = self._close_series(target)
        if target_series is None:
            return None

        best_score = 0.0
        for other in sorted(active_symbols):
            other_series = self._close_series(other)
            if other_series is None:
                return None
            aligned = pd.concat(
                [target_series.rename("target"), other_series.rename("other")],
                axis=1,
                join="inner",
            ).dropna()
            if len(aligned) < self.minimum_observations:
                return None
            returns = aligned.pct_change().dropna().tail(self.lookback_candles)
            if len(returns) < max(2, self.minimum_observations - 1):
                return None
            correlation = returns["target"].corr(returns["other"])
            if pd.isna(correlation):
                return None
            value = float(correlation)
            if abs(value) > abs(best_score):
                best_score = value

        return best_score

    def _close_series(self, symbol: str) -> pd.Series | None:
        try:
            rows = list(self.candle_loader(str(symbol).upper()) or [])
        except Exception:
            return None

        now_ms = time.time() * 1000.0
        points: dict[int, tuple[float, int]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            # A forming or explicitly unconfirmed candle must never enter a
            # return series. REST-seeded rows without an is_closed field are
            # accepted only when their close timestamp proves they completed.
            if row.get("is_closed") is False:
                continue
            try:
                open_time = int(row.get("open_time"))
                close_time = int(row.get("close_time"))
                close = float(row.get("close"))
            except (AttributeError, TypeError, ValueError, OverflowError):
                continue
            if (
                open_time <= 0
                or close_time <= open_time
                or close_time >= now_ms
                or not math.isfinite(close)
                or close <= 0
            ):
                continue
            points[open_time] = (close, close_time)

        if len(points) < self.minimum_observations:
            return None

        latest_close_time = max(value[1] for value in points.values())
        latest_age_seconds = max(0.0, (now_ms - latest_close_time) / 1000.0)
        if latest_age_seconds > self.maximum_latest_candle_age_seconds:
            return None

        index = sorted(points)
        return pd.Series(
            [points[key][0] for key in index],
            index=index,
            dtype="float64",
        )
