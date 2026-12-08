from __future__ import annotations

import json
import time

from core.bybit_market_stream import BybitMarketStream


def test_bybit_stream_consumes_spot_ticker_snapshot():
    stream = BybitMarketStream(["FETUSDT"])
    stream._consume_message(
        json.dumps(
            {
                "topic": "tickers.FETUSDT",
                "type": "snapshot",
                "ts": 1234567890,
                "data": {
                    "symbol": "FETUSDT",
                    "lastPrice": "0.2382",
                    "bid1Price": "0.2380",
                    "ask1Price": "0.2383",
                    "price24hPcnt": "0.0125",
                    "turnover24h": "12345.6",
                    "volume24h": "50000",
                },
            }
        )
    )

    ticker = stream.get_latest_ticker("FETUSDT")
    assert ticker is not None
    assert ticker["lastPrice"] == 0.2382
    assert ticker["bidPrice"] == 0.2380
    assert ticker["askPrice"] == 0.2383
    assert ticker["priceChangePercent"] == 1.25
    assert ticker["market_data_source"] == "BYBIT"


def test_bybit_stream_consumes_kline_snapshot_and_confirm():
    stream = BybitMarketStream(["FETUSDT"], intervals=("5m",))
    stream._consume_message(
        json.dumps(
            {
                "topic": "kline.5.FETUSDT",
                "type": "snapshot",
                "ts": 1234567890,
                "data": [
                    {
                        "start": 100000,
                        "end": 399999,
                        "interval": "5",
                        "open": "1.0",
                        "close": "1.1",
                        "high": "1.2",
                        "low": "0.9",
                        "volume": "10",
                        "turnover": "10.5",
                        "confirm": True,
                        "timestamp": 399999,
                    }
                ],
            }
        )
    )

    rows = stream.get_kline_history("FETUSDT", "5m", 60)
    assert len(rows) == 1
    assert rows[0]["open_time"] == 100000
    assert rows[0]["close_time"] == 399999
    assert rows[0]["close"] == 1.1
    assert rows[0]["is_closed"] is True
    assert stream.get_latest_closed_kline("FETUSDT", "5m")["open_time"] == 100000


def test_bybit_stream_seeded_rest_history_is_exposed_to_runtime():
    stream = BybitMarketStream(["FETUSDT"], intervals=("5m",))
    seeded = stream.seed_kline_history(
        "FETUSDT",
        "5m",
        [
            {
                "open_time": i * 300000,
                "close_time": i * 300000 + 299999,
                "open": 1.0,
                "high": 1.1,
                "low": 0.9,
                "close": 1.05,
                "volume": 10.0,
                "market_data_source": "BYBIT",
                "market_data_transport": "REST_COLD_START",
            }
            for i in range(1, 351)
        ],
    )

    assert seeded == 350
    rows = stream.get_kline_history("FETUSDT", "5m", 300)
    assert len(rows) == 300
    assert rows[0]["open_time"] == 51 * 300000
    assert rows[-1]["market_data_transport"] == "REST_COLD_START"



def test_bybit_spot_subscriptions_are_batched_to_ten_topics_per_request():
    stream = BybitMarketStream(["BTCUSDT", "ETHUSDT", "SOLUSDT"], intervals=("5m", "15m", "1h", "4h"))
    batches = stream.subscription_batches

    assert len(stream.topic_names) == 15
    assert [len(batch) for batch in batches] == [10, 5]
    assert all(len(batch) <= 10 for batch in batches)
    assert [topic for batch in batches for topic in batch] == stream.topic_names


def test_bybit_rest_ticker_mode_subscribes_to_klines_only_and_accepts_polled_ticker():
    stream = BybitMarketStream(["BTCUSDT", "ETHUSDT"], intervals=("5m", "15m"))
    stream.set_ticker_websocket_enabled(False)

    assert stream.stream_count == 4
    assert all(not topic.startswith("tickers.") for topic in stream.topic_names)
    assert stream.publish_ticker({
        "symbol": "BTCUSDT",
        "lastPrice": 80000,
        "bidPrice": 79999,
        "askPrice": 80001,
    }, transport="REST_POLL", received_at=1000.0) is True

    ticker = stream.get_latest_ticker("BTCUSDT")
    assert ticker is not None
    assert ticker["received_at"] == 1000.0
    assert ticker["market_data_transport"] == "REST_POLL"
    snapshot = stream.snapshot(now=1001.0)
    assert snapshot["ticker_websocket_enabled"] is False
    assert snapshot["ticker_transport"] == "REST_POLL"
    assert snapshot["ticker_rest_updates"] == 1
    assert snapshot["coverage_ticker_percent"] == 50.0

def test_bybit_stream_and_rest_publisher_reject_crossed_tickers():
    stream = BybitMarketStream(["BTCUSDT"], intervals=("5m",))
    stream._consume_ticker(
        {"data": {
            "symbol": "BTCUSDT", "lastPrice": "100",
            "bid1Price": "101", "ask1Price": "99",
            "turnover24h": "1000", "volume24h": "10",
            "price24hPcnt": "0.01",
        }},
        now=1_700_000_000.0,
    )
    assert stream.get_latest_ticker("BTCUSDT") is None
    assert stream.publish_ticker({
        "symbol": "BTCUSDT", "lastPrice": 100,
        "bidPrice": 101, "askPrice": 99,
    }) is False

    assert stream.publish_ticker({
        "symbol": "BTCUSDT", "lastPrice": 100,
        "bidPrice": 99, "askPrice": 101,
    }, received_at=1_700_000_001.0) is True


def test_bybit_stream_rejects_nonfinite_ticker_volume_and_kline_turnover():
    stream = BybitMarketStream(["BTCUSDT"], intervals=("5m",))
    stream._consume_ticker(
        {"data": {
            "symbol": "BTCUSDT",
            "lastPrice": "100",
            "bid1Price": "99",
            "ask1Price": "101",
            "turnover24h": "NaN",
            "volume24h": "10",
            "price24hPcnt": "0.01",
            "highPrice24h": "102",
            "lowPrice24h": "98",
        }},
        now=1_700_000_000.0,
    )
    stream._consume_kline(
        {
            "topic": "kline.5.BTCUSDT",
            "data": [{
                "start": 1_700_000_000_000,
                "end": 1_700_000_299_999,
                "open": "100",
                "high": "101",
                "low": "99",
                "close": "100",
                "volume": "10",
                "turnover": "Infinity",
                "confirm": True,
            }],
        },
        now=1_700_000_300.0,
    )

    assert stream.get_latest_ticker("BTCUSDT") is None
    assert stream.get_kline_history("BTCUSDT", "5m", 60) == []

def test_bybit_event_health_requires_a_valid_subscribed_market_update():
    stream = BybitMarketStream(["BTCUSDT"], intervals=("5m",))
    stream._connected = True

    # Subscription acknowledgements and data for unknown symbols are not
    # market events and must not make the stream appear fresh.
    stream._consume_message(json.dumps({"op": "subscribe", "success": True}))
    stream._consume_message(json.dumps({
        "topic": "tickers.ETHUSDT",
        "data": {
            "symbol": "ETHUSDT", "lastPrice": "100",
            "bid1Price": "99", "ask1Price": "101",
            "turnover24h": "1000", "volume24h": "10",
            "price24hPcnt": "0.01",
        },
    }))
    stream._consume_message(json.dumps({
        "topic": "tickers.BTCUSDT",
        "data": {
            "symbol": "BTCUSDT", "lastPrice": "NaN",
            "bid1Price": "99", "ask1Price": "101",
            "turnover24h": "1000", "volume24h": "10",
            "price24hPcnt": "0.01",
        },
    }))

    before = stream.snapshot()
    assert before["events_total"] == 0
    assert before["last_event_age_seconds"] is None
    assert before["event_stream_healthy"] is False

    stream._consume_message(json.dumps({
        "topic": "tickers.BTCUSDT",
        "data": {
            "symbol": "BTCUSDT", "lastPrice": "100",
            "bid1Price": "99", "ask1Price": "101",
            "turnover24h": "1000", "volume24h": "10",
            "price24hPcnt": "0.01",
        },
    }))
    after = stream.snapshot(now=time.time() + 1.0)
    assert after["events_total"] == 1
    assert after["last_event_age_seconds"] is not None
    assert after["event_stream_healthy"] is True

