"""Bybit public Spot market-data client used only for Paper market data.

The client intentionally has no order, account, fee, or execution responsibilities.
It normalizes Bybit's V5 Spot payloads into the field shape expected by the
existing Binance-oriented Paper strategy code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Iterable

import requests


_INTERVAL_TO_BYBIT = {
    "1m": "1",
    "3m": "3",
    "5m": "5",
    "15m": "15",
    "30m": "30",
    "1h": "60",
    "2h": "120",
    "4h": "240",
}


class BybitMarketDataError(RuntimeError):
    """Raised when a Bybit public market-data request is unsuccessful."""


def _valid_ohlcv(candle: dict[str, Any]) -> bool:
    try:
        open_time = int(candle["open_time"])
        close_time = int(candle["close_time"])
        open_price = float(candle["open"])
        high_price = float(candle["high"])
        low_price = float(candle["low"])
        close_price = float(candle["close"])
        volume = float(candle["volume"])
        return (
            open_time >= 0 and close_time > open_time
            and all(math.isfinite(value) and value > 0 for value in
                    (open_price, high_price, low_price, close_price))
            and math.isfinite(volume) and volume >= 0
            and math.isfinite(float(candle.get("quote_volume", 0.0)))
            and float(candle.get("quote_volume", 0.0)) >= 0
            and high_price >= max(open_price, close_price, low_price)
            and low_price <= min(open_price, close_price, high_price)
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


@dataclass
class BybitMarketDataClient:
    """Minimal unauthenticated Bybit V5 Spot market-data client."""

    base_url: str = "https://api.bybit.com"
    timeout_seconds: float = 12.0
    user_agent: str = "ShadowTradingBot/Paper-BybitMarketData"
    _ticker_session: requests.Session = field(default_factory=requests.Session, init=False, repr=False)

    def _get(
        self,
        path: str,
        params: dict[str, Any],
        *,
        session: requests.Session | None = None,
    ) -> dict[str, Any]:
        try:
            response = (session or requests).get(
                f"{self.base_url.rstrip('/')}{path}",
                params=params,
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise BybitMarketDataError(str(exc)) from exc

        if response.status_code in {403, 429}:
            raise BybitMarketDataError(
                f"Bybit HTTP {response.status_code} for {path}: {response.text[:300]}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise BybitMarketDataError(
                f"Bybit returned non-JSON HTTP {response.status_code} for {path}"
            ) from exc

        if response.status_code >= 400:
            raise BybitMarketDataError(
                f"Bybit HTTP {response.status_code} for {path}: {payload}"
            )
        if not isinstance(payload, dict) or payload.get("retCode") != 0:
            raise BybitMarketDataError(
                f"Bybit API error for {path}: {payload}"
            )
        return payload

    @staticmethod
    def _as_float(value: Any, default: float = 0.0) -> float:
        try:
            result = float(value)
            return result if math.isfinite(result) else default
        except (TypeError, ValueError, OverflowError):
            return default

    @staticmethod
    def _strict_float(value: Any, *, missing_default: float = 0.0) -> float:
        """Keep malformed present fields invalid instead of silently turning them into zero."""
        if value is None or value == "":
            return float(missing_default)
        if isinstance(value, bool):
            return math.nan
        try:
            result = float(value)
        except (TypeError, ValueError, OverflowError):
            return math.nan
        return result if math.isfinite(result) else math.nan

    @staticmethod
    def _normalize_ticker(item: dict[str, Any]) -> dict[str, Any]:
        last = BybitMarketDataClient._strict_float(item.get("lastPrice"), missing_default=math.nan)
        raw_bid = item.get("bid1Price")
        raw_ask = item.get("ask1Price")
        bid = last if raw_bid in (None, "") else BybitMarketDataClient._strict_float(raw_bid)
        ask = last if raw_ask in (None, "") else BybitMarketDataClient._strict_float(raw_ask)
        volume = BybitMarketDataClient._strict_float(item.get("volume24h"))
        turnover = BybitMarketDataClient._strict_float(item.get("turnover24h"))
        price_change_fraction = BybitMarketDataClient._strict_float(item.get("price24hPcnt"))
        return {
            "symbol": str(item.get("symbol", "")).upper(),
            "lastPrice": last,
            "bidPrice": bid,
            "askPrice": ask,
            "volume": volume,
            "quoteVolume": turnover,
            "priceChangePercent": price_change_fraction * 100.0,
            "highPrice": BybitMarketDataClient._strict_float(item.get("highPrice24h")),
            "lowPrice": BybitMarketDataClient._strict_float(item.get("lowPrice24h")),
            "market_data_source": "BYBIT",
        }

    @staticmethod
    def _valid_ticker(ticker: dict[str, Any]) -> bool:
        try:
            last = float(ticker["lastPrice"])
            bid = float(ticker["bidPrice"])
            ask = float(ticker["askPrice"])
            values = (
                last, bid, ask, float(ticker["volume"]), float(ticker["quoteVolume"]),
                float(ticker["priceChangePercent"]), float(ticker["highPrice"]),
                float(ticker["lowPrice"]),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        return (
            all(math.isfinite(value) for value in values)
            and last > 0
            and min(bid, ask, values[3], values[4], values[6], values[7]) >= 0
            and not (bid > 0 and ask > 0 and bid > ask)
        )

    def fetch_tickers(self, symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
        wanted = {str(symbol).upper() for symbol in symbols}
        if not wanted:
            return {}
        payload = self._get("/v5/market/tickers", {"category": "spot"})
        rows = ((payload.get("result") or {}).get("list") or [])
        result: dict[str, dict[str, Any]] = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol", "")).upper()
            if symbol in wanted:
                ticker = self._normalize_ticker(item)
                if self._valid_ticker(ticker):
                    result[symbol] = ticker
        return result

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        """Fetch one Spot ticker only, using a reusable HTTP connection."""
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise ValueError("symbol is required")
        payload = self._get(
            "/v5/market/tickers",
            {"category": "spot", "symbol": normalized_symbol},
            session=self._ticker_session,
        )
        rows = ((payload.get("result") or {}).get("list") or [])
        item = next(
            (
                row for row in rows
                if isinstance(row, dict)
                and str(row.get("symbol") or "").upper() == normalized_symbol
            ),
            None,
        )
        if item is None:
            raise BybitMarketDataError(f"Bybit ticker missing for {normalized_symbol}")
        ticker = self._normalize_ticker(item)
        if not self._valid_ticker(ticker):
            raise BybitMarketDataError(f"Bybit ticker contains invalid or inconsistent values for {normalized_symbol}")
        ticker["event_time"] = payload.get("time") or item.get("ts")
        return ticker

    def close(self) -> None:
        """Close the persistent ticker connection pool."""
        self._ticker_session.close()

    def fetch_klines(
        self,
        symbol: str,
        interval: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        interval_key = str(interval)
        bybit_interval = _INTERVAL_TO_BYBIT.get(interval_key)
        if bybit_interval is None:
            raise ValueError(f"Unsupported Bybit interval: {interval}")
        bounded_limit = max(1, min(int(limit), 1000))
        payload = self._get(
            "/v5/market/kline",
            {
                "category": "spot",
                "symbol": str(symbol).upper(),
                "interval": bybit_interval,
                "limit": bounded_limit,
            },
        )
        rows = ((payload.get("result") or {}).get("list") or [])
        interval_seconds = {
            "1m": 60,
            "3m": 180,
            "5m": 300,
            "15m": 900,
            "30m": 1800,
            "1h": 3600,
            "2h": 7200,
            "4h": 14400,
        }[interval_key]
        candles: list[dict[str, Any]] = []
        for row in reversed(rows):
            if not isinstance(row, list) or len(row) < 6:
                continue
            try:
                open_time = int(float(row[0]))
            except (TypeError, ValueError, OverflowError, IndexError):
                continue
            candle = {
                "open_time": open_time,
                "open": self._strict_float(row[1], missing_default=math.nan),
                "high": self._strict_float(row[2], missing_default=math.nan),
                "low": self._strict_float(row[3], missing_default=math.nan),
                "close": self._strict_float(row[4], missing_default=math.nan),
                "volume": self._strict_float(row[5], missing_default=math.nan),
                "quote_volume": self._strict_float(row[6]) if len(row) > 6 else 0.0,
                "close_time": open_time + interval_seconds * 1000 - 1,
            }
            if _valid_ohlcv(candle):
                candles.append(candle)
        return candles
