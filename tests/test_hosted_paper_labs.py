from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from core.hosted_paper_labs import HostedPaperLabRunner
from trade_manager.correlation_provider import KlineCorrelationProvider
from trade_manager.integration_contracts import RiskSizingRequest
from trade_manager.models import Position, PositionSide, PositionStatus
from trade_manager.risk_manager import PositionExitDecision, PositionExitReason


class FakeResult:
    def __init__(self, rowcount=0, rows=None):
        self.rowcount = rowcount
        self.rows = list(rows or [])

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeDatabase:
    def __init__(self):
        self.rows = {}


class FakeConnection:
    def __init__(self, database):
        self.database = database
        self.closed = False

    def execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        if normalized.startswith("CREATE TABLE") or normalized.startswith("CREATE INDEX"):
            return FakeResult()
        if normalized.startswith("INSERT INTO PAPER_EVIDENCE"):
            evidence_type, identity_key, payload = params
            key = (evidence_type, identity_key)
            if key in self.database.rows and "DO UPDATE" not in normalized:
                return FakeResult(rowcount=0)
            self.database.rows[key] = json.loads(payload)
            return FakeResult(rowcount=1)
        if normalized.startswith("SELECT IDENTITY_KEY"):
            evidence_type = params[0]
            identities = set(params[1])
            return FakeResult(rows=[
                (identity,) for (kind, identity) in self.database.rows
                if kind == evidence_type and identity in identities
            ])
        if normalized.startswith("SELECT PAYLOAD"):
            evidence_type = params[0]
            return FakeResult(rows=[
                (payload,)
                for (kind, _), payload in self.database.rows.items()
                if kind == evidence_type
            ])
        if normalized.startswith("SELECT COUNT(*)"):
            evidence_type = params[0]
            return FakeResult(rows=[(
                sum(1 for kind, _ in self.database.rows if kind == evidence_type),
            )])
        if normalized.startswith("DELETE FROM PAPER_EVIDENCE"):
            evidence_type = params[0]
            limit = int(params[1])
            keys = [key for key in self.database.rows if key[0] == evidence_type][:limit]
            for key in keys:
                self.database.rows.pop(key, None)
            return FakeResult()
        raise AssertionError(f"Unhandled SQL: {normalized}")

    def commit(self):
        return None

    def close(self):
        self.closed = True


class FakeStream:
    def __init__(self, venue, symbols):
        self.venue = venue
        self.symbols = tuple(symbols)
        self.started = False
        self.histories = {}
        self.prices = {
            symbol: 100.0 + (10.0 if venue == "OKX" else 5.0 if venue == "BYBIT" else 0.0)
            for symbol in symbols
        }

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def snapshot(self, now=None):
        return {
            "available": True,
            "connected": True,
            "event_stream_healthy": True,
            "tickers_with_latest": len(self.prices),
            "coverage_kline_percent": 100.0,
            "last_error": None,
        }

    def get_latest_ticker(self, symbol):
        price = self.prices.get(symbol.upper())
        if price is None:
            return None
        now = time.time()
        return {
            "symbol": symbol.upper(),
            "lastPrice": price,
            "bidPrice": price * 0.9999,
            "askPrice": price * 1.0001,
            "quoteVolume": 1_000_000.0,
            "received_at": now,
            "market_data_source": self.venue,
        }

    def get_kline_history(self, symbol, interval, limit):
        rows = self.histories.get((str(symbol).upper(), str(interval)), [])
        return list(rows)[-int(limit):]

    def seed_kline_history(self, symbol, interval, rows):
        return len(list(rows))


class FakeWarmupClient:
    def __init__(self, supported_symbols, missing_series=None):
        self.supported_symbols = set(supported_symbols)
        self.missing_series = set(missing_series or ())
        self.fetch_tickers_calls = 0
        self.fetch_kline_calls = []

    def fetch_tickers(self, symbols):
        self.fetch_tickers_calls += 1
        return {
            symbol: {"symbol": symbol, "lastPrice": 100.0}
            for symbol in symbols
            if symbol in self.supported_symbols
        }

    def fetch_klines(self, symbol, interval, limit):
        self.fetch_kline_calls.append((symbol, interval, limit))
        if (symbol, interval) in self.missing_series:
            return []
        now = int(time.time() * 1000)
        interval_ms = {"5m": 300000, "15m": 900000, "1h": 3600000, "4h": 14400000}[interval]
        return [
            {
                "open_time": now - (limit - index) * interval_ms,
                "close_time": now - (limit - index) * interval_ms + interval_ms - 1,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1000.0,
            }
            for index in range(limit)
        ]


def _runner(database, telegram_notifier=None):
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    # MAIN already owns and has started this shared Binance stream.
    binance_stream = FakeStream("BINANCE", symbols)
    binance_stream.start()
    return HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=binance_stream,
        bybit_stream=FakeStream("BYBIT", symbols),
        okx_stream=FakeStream("OKX", symbols),
        database_url="postgres://test",
        initial_cash=1000.0,
        fee_rate=0.001,
        scan_batch_size=2,
        connect_factory=lambda _url: FakeConnection(database),
        telegram_notifier=telegram_notifier,
    )




def _correlation_rows(values):
    now_ms = int(time.time() * 1000)
    latest_close = (now_ms // 300_000) * 300_000 - 1
    rows = []
    for index, value in enumerate(values):
        close_time = latest_close - (len(values) - index - 1) * 300_000
        open_time = close_time - 299_999
        rows.append({
            "open_time": open_time,
            "close_time": close_time,
            "open": value,
            "high": value * 1.001,
            "low": value * 0.999,
            "close": value,
            "volume": 1000.0,
            "is_closed": True,
        })
    return rows


def test_each_hosted_venue_wires_its_own_correlation_provider():
    runner = _runner(FakeDatabase())
    try:
        for venue in ("BYBIT", "OKX"):
            lab = runner.labs[venue]
            provider = lab.runtime.risk_gateway.correlation_provider

            assert isinstance(provider, KlineCorrelationProvider)
            assert provider is lab.correlation_provider
            assert lab.runtime.correlation_provider is provider
            assert provider.repository is lab.repository
            assert provider.candle_loader.__self__ is lab
            assert lab.runtime.risk_config.options.enable_correlation_control is True
            assert lab.runtime.risk_config.correlation.enabled is True
            assert lab.runtime.risk_config.correlation.maximum_correlation == 0.80

        bybit_rows = [{"venue_marker": "BYBIT"}]
        okx_rows = [{"venue_marker": "OKX"}]
        runner.labs["BYBIT"].stream.histories[("BTCUSDT", "5m")] = bybit_rows
        runner.labs["OKX"].stream.histories[("BTCUSDT", "5m")] = okx_rows

        assert runner.labs["BYBIT"].correlation_provider.candle_loader("BTCUSDT") == bybit_rows
        assert runner.labs["OKX"].correlation_provider.candle_loader("BTCUSDT") == okx_rows
    finally:
        runner.close()


def test_hosted_venue_risk_gate_rejects_highly_correlated_open_assets():
    runner = _runner(FakeDatabase())
    try:
        lab = runner.labs["BYBIT"]
        lab.repository.add(Position(
            position_id="POS-BTC-CORRELATION",
            symbol="BTCUSDT",
            side=PositionSide.LONG,
            status=PositionStatus.OPEN,
            quantity=1.0,
            entry_price=100.0,
            current_price=100.0,
            stop_loss=90.0,
            take_profit=None,
        ))
        base = [100.0 + index + (index % 5) * 0.25 for index in range(70)]
        lab.stream.histories[("ETHUSDT", "5m")] = _correlation_rows(base)
        lab.stream.histories[("BTCUSDT", "5m")] = _correlation_rows([value * 1.7 for value in base])
        lab.runtime.update_market(
            "ETHUSDT",
            price=100.0,
            bid=99.95,
            ask=100.05,
            spread_percent=0.10,
            atr=1.0,
            volume_usdt=1_000_000.0,
            volatility=0.01,
            ema100=100.0,
        )
        account = lab.runtime.portfolio_provider.snapshot()
        approval = lab.runtime.risk_gateway.approve(RiskSizingRequest(
            symbol="ETHUSDT",
            entry_price=100.0,
            stop_loss=90.0,
            account_equity=account.account_equity,
            free_balance=account.free_margin,
            trade_mode="SCALP",
        ))

        assert approval.approved is False
        assert approval.reason == "CORRELATION_LIMIT"
        assert approval.metadata["correlation_score"] > 0.80
    finally:
        runner.close()


def test_state_snapshots_use_aligned_fifteen_minute_slots_but_force_is_immediate(monkeypatch):
    now = [18_001.0]
    monkeypatch.setattr("core.hosted_paper_labs.time.time", lambda: now[0])
    database = FakeDatabase()
    runner = _runner(database)
    try:
        lab = runner.labs["BYBIT"]
        saved_at = []
        monkeypatch.setattr(
            lab.state,
            "save",
            lambda _adapter, _repository: saved_at.append(now[0]) or True,
        )

        lab._save_state()
        assert saved_at == []

        now[0] = 18_899.0
        lab._save_state()
        assert saved_at == []

        now[0] = 18_900.0
        lab._save_state()
        assert saved_at == [18_900.0]

        # A material Paper transition bypasses the periodic checkpoint window.
        lab._save_state(force=True)
        assert saved_at == [18_900.0, 18_900.0]
        lab._save_state()
        assert saved_at == [18_900.0, 18_900.0]

        now[0] = 19_800.0
        lab._save_state()
        assert saved_at == [18_900.0, 18_900.0, 19_800.0]
    finally:
        runner.close()


def test_failed_durable_state_write_retries_within_sixty_seconds(monkeypatch):
    now = [18_001.0]
    monkeypatch.setattr("core.hosted_paper_labs.time.time", lambda: now[0])
    database = FakeDatabase()
    runner = _runner(database)
    try:
        lab = runner.labs["BYBIT"]
        attempts = []

        def fail_once_then_save(_adapter, _repository):
            attempts.append(now[0])
            if len(attempts) == 1:
                raise OSError("temporary Neon write failure")
            return True

        monkeypatch.setattr(lab.state, "save", fail_once_then_save)

        # Material state transitions still attempt an immediate durable write.
        assert lab._save_state(force=True) is False
        assert attempts == [18_001.0]
        assert lab.persistence_error is not None

        # Do not hammer Neon on every 30-second market cycle after a failure.
        now[0] = 18_030.0
        assert lab._save_state() is False
        assert attempts == [18_001.0]

        # But a failed financial snapshot is retried after at most 60 seconds,
        # without waiting for the next 15-minute routine checkpoint.
        now[0] = 18_062.0
        assert lab._save_state() is True
        assert attempts == [18_001.0, 18_062.0]
        assert lab.persistence_error is None

        now[0] = 18_070.0
        assert lab._save_state() is True
        assert attempts == [18_001.0, 18_062.0]
    finally:
        runner.close()


def test_required_existing_state_disables_lab_instead_of_creating_empty_account(monkeypatch):
    monkeypatch.setenv("PAPER_HOSTED_LAB_REQUIRE_EXISTING_STATE", "1")
    database = FakeDatabase()
    symbols = ["BTCUSDT", "ETHUSDT"]

    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=None,
        bybit_stream=FakeStream("BYBIT", symbols),
        okx_stream=None,
        database_url="postgres://test",
        initial_cash=1000.0,
        fee_rate=0.001,
        scan_batch_size=1,
        enabled_venues=["BYBIT"],
        connect_factory=lambda _url: FakeConnection(database),
    )

    assert runner.enabled is False
    assert "Required BYBIT Paper lab state is missing" in (runner.start_error or "")
    assert database.rows == {}


def test_hosted_lab_open_and_close_alerts_are_venue_specific_and_paper_only():
    database = FakeDatabase()
    sent_messages = []
    sent_event = threading.Event()

    def notify(message):
        sent_messages.append(message)
        sent_event.set()
        return True

    runner = _runner(database, telegram_notifier=notify)
    try:
        lab = runner.labs["BYBIT"]
        position = SimpleNamespace(
            symbol="BTCUSDT",
            quantity=0.025,
            entry_price=60000.0,
            stop_loss=59400.0,
        )
        lab._notify_paper_open(
            position,
            mode="SWING",
            score={"swing_score": 81},
        )
        assert sent_event.wait(timeout=1.0)
        open_message = sent_messages.pop(0)
        assert "BOT: BYBIT PAPER LAB" in open_message
        assert "VENUE: BYBIT SPOT ONLY" in open_message
        assert "=== PAPER BUY ===" in open_message
        assert "Score: 81/100" in open_message
        assert open_message.endswith("PAPER ONLY")

        sent_event.clear()
        lab._notify_paper_close({
            "venue": "BYBIT",
            "symbol": "BTCUSDT",
            "position_id": "POS-BYBIT-1",
            "trade_mode": "SWING",
            "close_reason": "TRAILING_STOP",
            "quantity": 0.025,
            "entry_price": 60000.0,
            "exit_price": 60600.0,
            "gross_pnl": 15.0,
            "fees": 1.5,
            "realized_pnl": 13.5,
        })
        assert sent_event.wait(timeout=1.0)
        close_message = sent_messages.pop(0)
        assert "BOT: BYBIT PAPER LAB" in close_message
        assert "=== PAPER SELL ===" in close_message
        assert "Reason: TRAILING_STOP" in close_message
        assert "Net P&L: +13.5000$" in close_message
        assert close_message.endswith("PAPER ONLY")
    finally:
        runner.close()


def test_hosted_lab_telegram_failure_is_non_fatal():
    database = FakeDatabase()
    failed_event = threading.Event()

    def broken_notifier(_message):
        failed_event.set()
        raise RuntimeError("telegram unavailable")

    runner = _runner(database, telegram_notifier=broken_notifier)
    try:
        lab = runner.labs["OKX"]
        lab._notify_telegram("PAPER ONLY")
        # Wait for the worker to exercise the failing notifier. Dispatch must
        # remain non-blocking and the Paper lab state must remain unchanged.
        assert failed_event.wait(timeout=1.0)
        assert lab.entry_blocked == {}
    finally:
        runner.close()


def test_monitor_only_can_run_one_venue_without_postgres_or_extra_streams():
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    binance_stream = FakeStream("BINANCE", symbols)
    binance_stream.start()
    bybit_stream = FakeStream("BYBIT", symbols)

    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=binance_stream,
        bybit_stream=bybit_stream,
        okx_stream=None,
        database_url=None,
        enabled_venues=("BYBIT",),
        monitor_only=True,
        scan_batch_size=2,
    )
    try:
        assert runner.enabled is True
        assert runner.enabled_venues == ("BYBIT",)
        assert set(runner.labs) == {"BYBIT"}
        lab = runner.labs["BYBIT"]
        assert lab.monitor_only is True
        assert lab.state is None
        assert lab.outcomes.max_records == 10_000
        assert lab.entry_captures.max_records == 2_000

        runner.start()
        runner.process_cycle()

        assert bybit_stream.started is True
        assert binance_stream.started is True
        assert runner.snapshot()["mode"] == "MONITOR_ONLY"
        assert runner.snapshot()["enabled_venues"] == ["BYBIT"]
        assert lab.cycles == 1
    finally:
        runner.close()


def test_monitor_only_memory_guard_stops_hosted_feed_but_never_main_binance():
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    binance_stream = FakeStream("BINANCE", symbols)
    binance_stream.start()
    bybit_stream = FakeStream("BYBIT", symbols)
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=binance_stream,
        bybit_stream=bybit_stream,
        database_url=None,
        enabled_venues=("BYBIT",),
        monitor_only=True,
        scan_batch_size=2,
    )
    try:
        runner.start()
        runner._max_memory_mb = 405.0
        runner.process_cycle()

        assert runner.snapshot()["memory_guard"] is True
        assert runner.snapshot()["monitor_streams_stopped_by_guard"] is True
        assert bybit_stream.started is False
        assert binance_stream.started is True
        assert runner.labs["BYBIT"].pause_new_entries is True
    finally:
        runner.close()


def test_monitor_only_scores_candidates_without_opening_positions_or_writing_evidence(monkeypatch):
    import core.hosted_paper_labs as hosted_module

    symbols = ["BTCUSDT"]
    binance_stream = FakeStream("BINANCE", symbols)
    binance_stream.start()
    bybit_stream = FakeStream("BYBIT", symbols)
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=binance_stream,
        bybit_stream=bybit_stream,
        database_url=None,
        enabled_venues=("BYBIT",),
        monitor_only=True,
        scan_batch_size=1,
    )
    lab = runner.labs["BYBIT"]
    try:
        # MAIN owns the new RENDER_SERVICE_ID state key. Hosted labs retain
        # their existing venue-scoped PostgresPaperLabState and must not share it.
        assert lab.runtime._paper_state_store_enabled is False
        assert lab.runtime.paper_state_store is None
        assert lab.runtime.last_paper_state_reconciliation["durable_state_required"] is False
        lab.symbols = ("BTCUSDT",)
        lab.universe_ready = True
        frames = {"5m": [{}], "15m": [{}], "1h": [{}], "4h": [{}]}
        monkeypatch.setattr(lab, "_frames", lambda _symbol: frames)
        monkeypatch.setattr(lab, "_frames_are_ready", lambda _frames, _now: True)
        monkeypatch.setattr(
            hosted_module,
            "score_symbol",
            lambda *_args: {
                "trade_mode": "SWING",
                "signal": "BUY",
                "score": 91,
                "swing_score": 91,
                "swing_signal": "BUY",
                "scalp_score": 20,
                "scalp_signal": "HOLD",
            },
        )

        def forbidden_entry(*_args, **_kwargs):
            pytest.fail("monitor-only must never invoke the Paper entry path")

        monkeypatch.setattr(lab, "_try_entry", forbidden_entry)
        cash_before = lab.adapter.balance.cash
        lab.process_cycle()

        assert lab.scored_symbols == 1
        assert lab.monitor_candidates == 1
        assert lab.entry_blocked["MONITOR_ONLY_ENTRIES_DISABLED"] == 1
        assert lab.repository.get_all() == []
        assert lab.adapter.balance.cash == pytest.approx(cash_before)
        assert lab.state is None
        assert lab.persistence_error is None
        assert lab.outcome_persistence_error is None
    finally:
        runner.close()


def test_hosted_runner_creates_three_isolated_paper_accounts_and_state_namespaces():
    database = FakeDatabase()
    runner = _runner(database)

    assert runner.enabled is True
    assert set(runner.labs) == {"BINANCE", "BYBIT", "OKX"}
    assert len({id(lab.runtime) for lab in runner.labs.values()}) == 3
    assert len({id(lab.adapter) for lab in runner.labs.values()}) == 3
    assert len({id(lab.repository) for lab in runner.labs.values()}) == 3
    assert {
        evidence_type
        for evidence_type, _identity in database.rows
        if evidence_type.startswith("PAPER_LAB_STATE_")
    } == {
        "PAPER_LAB_STATE_BINANCE",
        "PAPER_LAB_STATE_BYBIT",
        "PAPER_LAB_STATE_OKX",
    }

    runner.close()


def test_hosted_lab_state_restores_each_venue_cash_without_cross_contamination():
    database = FakeDatabase()
    first = _runner(database)
    first.labs["BINANCE"].adapter.balance.cash = 925.0
    first.labs["BYBIT"].adapter.balance.cash = 850.0
    first.labs["OKX"].adapter.balance.cash = 775.0
    for lab in first.labs.values():
        lab._save_state(force=True)
    first.close()

    second = _runner(database)
    assert second.labs["BINANCE"].adapter.balance.cash == pytest.approx(925.0)
    assert second.labs["BYBIT"].adapter.balance.cash == pytest.approx(850.0)
    assert second.labs["OKX"].adapter.balance.cash == pytest.approx(775.0)
    second.close()


def test_hosted_labs_update_positions_from_their_own_exchange_prices():
    database = FakeDatabase()
    runner = _runner(database)
    try:
        for venue, lab in runner.labs.items():
            price = {"BINANCE": 100.0, "BYBIT": 105.0, "OKX": 110.0}[venue]
            lab.runtime.update_market(
                "BTCUSDT",
                price=price,
                bid=price * 0.9999,
                ask=price * 1.0001,
                spread_percent=0.02,
                atr=1.0,
                volume_usdt=1_000_000.0,
                ema100=price * 0.95,
            )
            position = lab.runtime.open_position(
                "BTCUSDT", price, price - 5.0, trade_mode="SCALP"
            )
            assert position is not None
            lab.stream.prices["BTCUSDT"] = price + 1.0

        for lab in runner.labs.values():
            lab._update_positions(time.time())

        assert runner.labs["BINANCE"].runtime.market.price["BTCUSDT"] == pytest.approx(101.0)
        assert runner.labs["BYBIT"].runtime.market.price["BTCUSDT"] == pytest.approx(106.0)
        assert runner.labs["OKX"].runtime.market.price["BTCUSDT"] == pytest.approx(111.0)
    finally:
        runner.close()


def test_resource_guard_pauses_new_entries_without_stopping_existing_streams():
    database = FakeDatabase()
    runner = _runner(database)
    try:
        runner.start()
        runner._max_memory_mb = 405.0
        runner.process_cycle()
        assert all(lab.pause_new_entries for lab in runner.labs.values())
        assert runner.snapshot()["memory_guard"] is True
        assert all(lab.stream.started is True for lab in runner.labs.values())
    finally:
        runner.close()



def test_hosted_runner_scans_every_venue_each_main_cycle():
    database = FakeDatabase()
    runner = _runner(database)
    try:
        runner.process_cycle()
        assert all(lab.scan_cursor == 2 for lab in runner.labs.values())

        runner.process_cycle()
        assert all(lab.scan_cursor == 0 for lab in runner.labs.values())

        runner.process_cycle()
        assert all(lab.scan_cursor == 2 for lab in runner.labs.values())
        assert runner.snapshot()["entry_scan_venues"] == ["BINANCE", "BYBIT", "OKX"]
    finally:
        runner.close()


def test_hosted_lab_does_not_run_exit_watchdog_with_stale_position_prices(monkeypatch):
    database = FakeDatabase()
    runner = _runner(database)
    lab = runner.labs["BYBIT"]
    try:
        lab.runtime.update_market(
            "BTCUSDT",
            price=100.0,
            bid=99.99,
            ask=100.01,
            spread_percent=0.02,
            atr=1.0,
            volume_usdt=1_000_000.0,
            ema100=90.0,
        )
        position = lab.runtime.open_position(
            "BTCUSDT", 100.0, 95.0, trade_mode="SCALP"
        )
        assert position is not None

        lab.stream.prices.pop("BTCUSDT", None)

        def forbidden_watchdog():
            pytest.fail("Exit watchdog must not act on a stale venue mark price")

        monkeypatch.setattr(lab.runtime, "run_exit_watchdog", forbidden_watchdog)
        lab._update_positions(time.time())

        assert lab.repository.get(position.position_id).status.name == "OPEN"
        assert lab.entry_blocked["EXIT_WATCHDOG_VENUE_PRICE_STALE"] == 1
    finally:
        runner.close()



def test_startup_memory_guard_disables_labs_before_opening_streams(monkeypatch):
    database = FakeDatabase()
    monkeypatch.setattr(
        HostedPaperLabRunner,
        "_memory_mb",
        staticmethod(lambda: 405.0),
    )
    runner = _runner(database)

    assert runner.enabled is False
    assert "startup memory guard" in runner.start_error
    assert runner.labs == {}
    assert runner.snapshot()["memory_guard"] is True



def test_startup_memory_abort_prevents_cold_warmup_and_later_venue(monkeypatch):
    database = FakeDatabase()
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    binance_stream = FakeStream("BINANCE", symbols)
    binance_stream.start()
    bybit_stream = FakeStream("BYBIT", symbols)
    okx_stream = FakeStream("OKX", symbols)
    warmup_client = FakeWarmupClient(symbols)
    memory_samples = 0

    def memory_mb():
        nonlocal memory_samples
        memory_samples += 1
        # Three constructor samples and the Binance feed-start sample are
        # safe. The Bybit feed-start sample trips the guard before REST starts.
        return 405.0 if memory_samples == 5 else 300.0

    monkeypatch.setattr(
        HostedPaperLabRunner,
        "_memory_mb",
        staticmethod(memory_mb),
    )
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=binance_stream,
        bybit_stream=bybit_stream,
        okx_stream=okx_stream,
        database_url="postgres://test",
        bybit_client=warmup_client,
        okx_client=FakeWarmupClient(symbols),
        initial_cash=1000.0,
        fee_rate=0.001,
        scan_batch_size=2,
        connect_factory=lambda _url: FakeConnection(database),
    )

    with pytest.raises(RuntimeError, match="startup memory guard"):
        runner.start()

    assert runner.started_venues == ["BINANCE", "BYBIT"]
    assert runner.labs["BYBIT"]._warmup_thread is None
    assert warmup_client.fetch_tickers_calls == 0
    assert warmup_client.fetch_kline_calls == []
    assert runner.snapshot()["warmup_sequence_status"] == "RESOURCE_GUARD"
    # Paper mode keeps the started venue feed alive in case positions need
    # exit management; the next venue is never started.
    assert bybit_stream.started is True
    assert okx_stream.started is False
    runner.close()

    assert bybit_stream.started is False
    assert okx_stream.started is False


def test_multiple_venue_cold_warmups_are_serialized():
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    binance_stream = FakeStream("BINANCE", symbols)
    binance_stream.start()
    bybit_stream = FakeStream("BYBIT", symbols)
    okx_stream = FakeStream("OKX", symbols)
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=binance_stream,
        bybit_stream=bybit_stream,
        okx_stream=okx_stream,
        database_url=None,
        bybit_client=FakeWarmupClient(symbols),
        okx_client=FakeWarmupClient(symbols),
        enabled_venues=("BYBIT", "OKX"),
        monitor_only=True,
        scan_batch_size=2,
    )

    bybit_started = threading.Event()
    bybit_release = threading.Event()
    okx_started = threading.Event()
    okx_release = threading.Event()
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0, "order": []}

    def controlled_warmup(venue, started, release):
        with lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            state["order"].append(f"{venue}_START")
        started.set()
        release.wait(timeout=2.0)
        with lock:
            state["order"].append(f"{venue}_END")
            state["active"] -= 1
        runner.labs[venue].universe_ready = True

    runner.labs["BYBIT"]._seed_history = (
        lambda: controlled_warmup("BYBIT", bybit_started, bybit_release)
    )
    runner.labs["OKX"]._seed_history = (
        lambda: controlled_warmup("OKX", okx_started, okx_release)
    )

    try:
        runner.start()
        assert bybit_started.wait(timeout=1.0)
        assert not okx_started.wait(timeout=0.1)

        bybit_release.set()
        assert okx_started.wait(timeout=1.0)
        assert state["max_active"] == 1

        okx_release.set()
        sequencer = runner._warmup_sequence_thread
        assert sequencer is not None
        sequencer.join(timeout=1.0)

        assert not sequencer.is_alive()
        assert state["max_active"] == 1
        assert state["order"] == [
            "BYBIT_START",
            "BYBIT_END",
            "OKX_START",
            "OKX_END",
        ]
        snapshot = runner.snapshot()
        assert snapshot["warmup_sequence_status"] == "COMPLETE"
        assert snapshot["warmup_sequence_completed"] == ["BYBIT", "OKX"]
    finally:
        bybit_release.set()
        okx_release.set()
        runner.close()


def test_sequential_warmup_resource_guard_cancels_current_and_later_venues(monkeypatch):
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    binance_stream = FakeStream("BINANCE", symbols)
    binance_stream.start()
    bybit_stream = FakeStream("BYBIT", symbols)
    okx_stream = FakeStream("OKX", symbols)
    rss = {"mb": 300.0}
    monkeypatch.setattr(
        HostedPaperLabRunner,
        "_memory_mb",
        staticmethod(lambda: rss["mb"]),
    )
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=binance_stream,
        bybit_stream=bybit_stream,
        okx_stream=okx_stream,
        database_url=None,
        bybit_client=FakeWarmupClient(symbols),
        okx_client=FakeWarmupClient(symbols),
        enabled_venues=("BYBIT", "OKX"),
        monitor_only=True,
        scan_batch_size=2,
    )
    bybit_started = threading.Event()
    okx_started = threading.Event()

    def wait_until_cancelled():
        bybit_started.set()
        if runner.labs["BYBIT"]._warmup_stop.wait(timeout=2.0):
            runner.labs["BYBIT"]._mark_warmup_cancelled()

    runner.labs["BYBIT"]._seed_history = wait_until_cancelled
    runner.labs["OKX"]._seed_history = lambda: okx_started.set()

    try:
        runner.start()
        assert bybit_started.wait(timeout=1.0)
        rss["mb"] = 405.0
        runner.process_cycle()

        sequencer = runner._warmup_sequence_thread
        assert sequencer is not None
        sequencer.join(timeout=2.0)

        assert not sequencer.is_alive()
        assert okx_started.is_set() is False
        assert runner.snapshot()["warmup_sequence_status"] == "RESOURCE_GUARD"
        assert runner.snapshot()["warmup_sequence_completed"] == []
        assert runner.snapshot()["warmup_sequence_current"] is None
        assert runner.snapshot()["monitor_streams_stopped_by_guard"] is True
        assert binance_stream.started is True
        assert bybit_stream.started is False
        assert okx_stream.started is False
    finally:
        runner.close()


def test_unready_warmup_stops_sequence_before_later_venues():
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    binance_stream = FakeStream("BINANCE", symbols)
    binance_stream.start()
    bybit_stream = FakeStream("BYBIT", symbols)
    okx_stream = FakeStream("OKX", symbols)
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=binance_stream,
        bybit_stream=bybit_stream,
        okx_stream=okx_stream,
        database_url=None,
        bybit_client=FakeWarmupClient(symbols),
        okx_client=FakeWarmupClient(symbols),
        enabled_venues=("BYBIT", "OKX"),
        monitor_only=True,
        scan_batch_size=2,
    )
    bybit_finished = threading.Event()
    okx_started = threading.Event()

    def failed_bybit_warmup():
        runner.labs["BYBIT"].warmup_error = "SYMBOL_PREFLIGHT_FAILED"
        runner.labs["BYBIT"].universe_ready = False
        bybit_finished.set()

    runner.labs["BYBIT"]._seed_history = failed_bybit_warmup
    runner.labs["OKX"]._seed_history = lambda: okx_started.set()

    try:
        runner.start()
        assert bybit_finished.wait(timeout=1.0)
        sequencer = runner._warmup_sequence_thread
        assert sequencer is not None
        sequencer.join(timeout=1.0)

        assert not sequencer.is_alive()
        assert okx_started.is_set() is False
        assert runner.snapshot()["warmup_sequence_status"] == "WARMUP_FAILED"
        assert runner.snapshot()["warmup_sequence_completed"] == []
        assert runner.snapshot()["warmup_sequence_current"] is None
    finally:
        runner.close()


def test_hosted_lane_context_does_not_reuse_the_other_lanes_score():
    from core.hosted_paper_labs import _lane_context_missing

    swing_only = {
        "trade_mode": "SWING",
        "signal": "BUY",
        "score": 95,
        "swing_score": 95,
        "swing_signal": "BUY",
        "scalp_signal": "BUY",
        "scalp_confirmed_reversal": True,
    }
    scalp_only = {
        "trade_mode": "SCALP",
        "signal": "BUY",
        "score": 95,
        "scalp_score": 95,
        "scalp_signal": "BUY",
        "swing_signal": "BUY",
    }

    assert _lane_context_missing(swing_only, "SCALP") == ["scalp_score"]
    assert _lane_context_missing(scalp_only, "SWING") == ["swing_score"]


def test_hosted_scalp_lane_requires_reversal_or_recovery_context_field():
    from core.hosted_paper_labs import _lane_context_missing

    score = {
        "trade_mode": "SCALP",
        "score": 70,
        "scalp_score": 70,
        "scalp_signal": "BUY",
        "swing_score": 35,
        "swing_signal": "HOLD",
    }
    assert _lane_context_missing(score, "SCALP") == [
        "scalp_reversal_or_recovery_confirmation"
    ]


def test_hosted_lane_context_accepts_complete_independent_lanes():
    from core.hosted_paper_labs import _lane_context_missing

    scalp = {
        "trade_mode": "SCALP",
        "score": 70,
        "scalp_score": 70,
        "scalp_signal": "BUY",
        "scalp_confirmed_reversal": False,
        "scalp_recovery_confirmation": True,
    }
    swing = {
        "trade_mode": "SWING",
        "score": 82,
        "swing_score": 82,
        "swing_signal": "BUY",
    }
    assert _lane_context_missing(scalp, "SCALP") == []
    assert _lane_context_missing(swing, "SWING") == []



def test_hosted_lab_persists_entry_v2_candidate_with_all_gate_results():
    database = FakeDatabase()
    runner = _runner(database)
    lab = runner.labs["BYBIT"]
    try:
        capture = SimpleNamespace(
            capture_id="bybit-entry-capture-1",
            symbol="BTCUSDT",
            to_dict=lambda: {
                "schema_version": 2,
                "capture_id": "bybit-entry-capture-1",
                "symbol": "BTCUSDT",
                "entry_scenario": {"structure": {"timeframes": ["5m", "15m"]}},
                "v2_decision": {"approved": False, "failed_gate": "NO_TARGET_MEETS_RR"},
            },
        )
        brain_record = SimpleNamespace(
            allowed=False,
            brain_action="HOLD",
            brain_reason="BEAR_NO_TARGET_TIGHT_STOP",
            brain_confidence=96.0,
        )
        lab._persist_candidate_capture(
            capture,
            score={"scalp_score": 72, "swing_score": 48},
            mode="SCALP",
            entry_price=100.0,
            stop_loss=99.0,
            economics={"approved": True, "reward_risk": 1.3},
            decision="REJECTED_BRAIN_AUTHORITY",
            failed_gate="BEAR_NO_TARGET_TIGHT_STOP",
            brain_record=brain_record,
            market_regime="BEARISH",
        )

        key = ("ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB", "bybit-entry-capture-1")
        record = database.rows[key]
        assert record["venue"] == "BYBIT"
        assert record["market_regime"] == "BEARISH"
        assert record["candidate"]["market_regime"] == "BEARISH"
        assert record["candidate"]["trade_mode"] == "SCALP"
        assert record["candidate"]["score"] == 72
        assert record["entry_economics"]["approved"] is True
        assert record["brain_authority"]["allowed"] is False
        assert record["brain_authority"]["reason"] == "BEAR_NO_TARGET_TIGHT_STOP"
        assert record["final_decision"] == "REJECTED_BRAIN_AUTHORITY"
        assert record["failed_gate"] == "BEAR_NO_TARGET_TIGHT_STOP"
    finally:
        runner.close()


def test_hosted_candidate_evidence_failure_never_changes_paper_gate_flow():
    database = FakeDatabase()
    runner = _runner(database)
    lab = runner.labs["OKX"]
    try:
        capture = SimpleNamespace(
            capture_id="okx-entry-capture-2",
            symbol="ETHUSDT",
            to_dict=lambda: {
                "capture_id": "okx-entry-capture-2",
                "symbol": "ETHUSDT",
            },
        )

        def broken_append(_record):
            raise OSError("evidence storage unavailable")

        lab.entry_captures.append = broken_append
        # The diagnostic writer is best-effort and cannot raise into the
        # independently controlled Paper entry / Risk / execution path.
        lab._persist_candidate_capture(
            capture,
            score={"swing_score": 83},
            mode="SWING",
            entry_price=2500.0,
            stop_loss=2450.0,
            economics={"approved": True},
            decision="PAPER_POSITION_OPENED",
            position_id="paper-position-okx-1",
        )
    finally:
        runner.close()



def test_closing_hosted_labs_never_stops_main_owned_binance_stream():
    runner = _runner(FakeDatabase())
    binance_stream = runner.labs["BINANCE"].stream
    bybit_stream = runner.labs["BYBIT"].stream
    okx_stream = runner.labs["OKX"].stream

    runner.start()
    runner.close()

    assert binance_stream.started is True
    assert bybit_stream.started is False
    assert okx_stream.started is False



def test_hosted_lab_compacts_old_synchronous_paper_order_responses():
    runner = _runner(FakeDatabase())
    lab = runner.labs["BINANCE"]
    try:
        lab.adapter.orders = {
            f"PAPER-{index}": {"order": index}
            for index in range(2005)
        }
        removed = lab._compact_order_history(keep=1000)

        assert removed == 1005
        assert len(lab.adapter.orders) == 1000
        assert next(iter(lab.adapter.orders)) == "PAPER-1005"
        assert list(lab.adapter.orders)[-1] == "PAPER-2004"
    finally:
        runner.close()



def test_hosted_lab_preflight_limits_scoring_to_supported_spot_symbols():
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    database = FakeDatabase()
    client = FakeWarmupClient({"BTCUSDT", "ETHUSDT", "LINKUSDT"})
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=FakeStream("BINANCE", symbols),
        bybit_stream=FakeStream("BYBIT", symbols),
        okx_stream=FakeStream("OKX", symbols),
        database_url="postgres://test",
        bybit_client=client,
        okx_client=FakeWarmupClient(set(symbols)),
        initial_cash=1000.0,
        fee_rate=0.001,
        scan_batch_size=2,
        connect_factory=lambda _url: FakeConnection(database),
    )
    try:
        bybit = runner.labs["BYBIT"]
        bybit._seed_history()
        assert client.fetch_tickers_calls == 1
        assert bybit.universe_ready is True
        assert bybit.symbols == ("BTCUSDT", "ETHUSDT", "LINKUSDT")
        assert bybit.unsupported_symbols == ("SOLUSDT",)
        assert len(client.fetch_kline_calls) == 3 * 4
        assert all(
            limit == 300
            for _symbol, interval, limit in client.fetch_kline_calls
            if interval == "5m"
        )
        assert bybit.snapshot()["supported_symbol_count"] == 3
        assert bybit.snapshot()["unsupported_symbols"] == ["SOLUSDT"]
    finally:
        runner.close()


def test_hosted_lab_preflight_requires_btc_spot_market():
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    database = FakeDatabase()
    client = FakeWarmupClient({"ETHUSDT", "SOLUSDT"})
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=FakeStream("BINANCE", symbols),
        bybit_stream=FakeStream("BYBIT", symbols),
        okx_stream=FakeStream("OKX", symbols),
        database_url="postgres://test",
        bybit_client=client,
        okx_client=FakeWarmupClient(set(symbols)),
        connect_factory=lambda _url: FakeConnection(database),
    )
    try:
        bybit = runner.labs["BYBIT"]
        bybit._seed_history()
        assert bybit.universe_ready is False
        assert bybit.warmup_error == "BTCUSDT_OR_SPOT_UNIVERSE_UNAVAILABLE"
        assert bybit.snapshot()["warmup_expected_series"] == 2 * 4
        bybit.process_cycle()
        assert bybit.entry_blocked["VENUE_SPOT_UNIVERSE_NOT_READY"] == 1
    finally:
        runner.close()


def test_failed_paper_state_commit_rolls_back_entry_and_pauses_retry(monkeypatch):
    runner = _runner(FakeDatabase())
    lab = runner.labs["BYBIT"]
    try:
        lab.runtime.update_market(
            "BTCUSDT", price=100.0, bid=99.99, ask=100.01,
            spread_percent=0.02, atr=1.0,
            volume_usdt=1_000_000.0, ema100=90.0,
        )
        account = lab.adapter.export_snapshot()
        positions = lab.repository.export_snapshot()
        orders = dict(lab.adapter.orders)
        opened = lab.runtime.open_position(
            "BTCUSDT", 100.0, 95.0, trade_mode="SCALP"
        )
        assert opened is not None

        def fail_save(_adapter, _repository):
            raise OSError("test state persistence failure")

        monkeypatch.setattr(lab.state, "save", fail_save)
        assert lab._rollback_unpersisted_entry(account, positions, orders) is False
        assert lab.adapter.balance.cash == pytest.approx(account["cash"])
        assert lab.adapter.balance.assets == account["assets"]
        assert lab.repository.get_open_positions() == []
        assert lab.adapter.orders == orders
        assert lab.persistence_error is not None
    finally:
        runner.close()



def test_hosted_lab_excludes_one_symbol_with_incomplete_cold_history_without_freezing_venue():
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    database = FakeDatabase()
    client = FakeWarmupClient(
        set(symbols),
        missing_series={("SOLUSDT", "15m")},
    )
    runner = HostedPaperLabRunner(
        symbols=symbols,
        binance_stream=FakeStream("BINANCE", symbols),
        bybit_stream=FakeStream("BYBIT", symbols),
        okx_stream=FakeStream("OKX", symbols),
        database_url="postgres://test",
        bybit_client=client,
        okx_client=FakeWarmupClient(set(symbols)),
        initial_cash=1000.0,
        fee_rate=0.001,
        scan_batch_size=2,
        connect_factory=lambda _url: FakeConnection(database),
    )
    try:
        bybit = runner.labs["BYBIT"]
        bybit._seed_history()
        assert bybit.universe_ready is True
        assert bybit.symbols == ("BTCUSDT", "ETHUSDT", "LINKUSDT")
        assert bybit.warmup_incomplete_symbols == ("SOLUSDT",)
        assert bybit.snapshot()["scoring_symbol_count"] == 3
    finally:
        runner.close()



def test_hosted_lab_outcome_write_failure_is_visible_and_blocks_future_entries(monkeypatch):
    import core.hosted_paper_labs as hosted_module

    runner = _runner(FakeDatabase())
    lab = runner.labs["OKX"]
    try:
        lab.repository.get_closed_positions = lambda: [
            SimpleNamespace(position_id="okx-closed-pending-outcome")
        ]
        monkeypatch.setattr(
            hosted_module,
            "build_paper_outcome_evidence",
            lambda position: {"position_id": position.position_id},
        )

        def fail_append(_record):
            lab.outcomes.last_error = "database write unavailable"
            return False

        lab.outcomes.append = fail_append
        lab._persist_new_outcomes()

        assert lab.outcome_persistence_error == "database write unavailable"
        assert lab.snapshot()["outcome_persistence_error"] == "database write unavailable"
        assert "okx-closed-pending-outcome" not in lab._reported_closed_ids
    finally:
        runner.close()


def test_hosted_lab_does_not_repost_already_persisted_outcomes(monkeypatch):
    import core.hosted_paper_labs as hosted_module

    database = FakeDatabase()
    runner = _runner(database)
    lab = runner.labs["OKX"]
    try:
        existing_id = "okx-closed-already-stored"
        new_id = "okx-closed-new"
        assert lab.outcomes.append({"position_id": existing_id, "symbol": "BTCUSDT"}) is True

        lab.repository.get_closed_positions = lambda: [
            SimpleNamespace(position_id=existing_id),
            SimpleNamespace(position_id=new_id),
        ]
        monkeypatch.setattr(
            hosted_module,
            "build_paper_outcome_evidence",
            lambda position: {"position_id": position.position_id},
        )
        appended = []
        original_append = lab.outcomes.append

        def track_append(record):
            appended.append(record["position_id"])
            return original_append(record)

        monkeypatch.setattr(lab.outcomes, "append", track_append)
        lab._persist_new_outcomes()

        assert appended == [new_id]
        assert lab._reported_closed_ids == {existing_id, new_id}
        assert lab.outcomes.last_error is None
        assert (lab.outcomes.evidence_type, existing_id) in database.rows
        assert (lab.outcomes.evidence_type, new_id) in database.rows
    finally:
        runner.close()


def test_hosted_lab_entry_capture_retention_is_bounded_per_venue():
    runner = _runner(FakeDatabase())
    try:
        assert all(
            lab.entry_captures.max_records == 2_000
            for lab in runner.labs.values()
        )
    finally:
        runner.close()



def test_hosted_freshness_guard_requires_recent_five_minute_data_for_both_lanes():
    from core.entry_freshness_audit import (
        audit_5m_entry_freshness,
        hosted_paper_entry_freshness_allowed,
    )

    now = 2_000_000.0
    stale_decision = {
        "open_time": int((now - 700.0) * 1000),
        "close_time": int((now - 400.0) * 1000),
    }
    current_open = {
        "open_time": int((now - 100.0) * 1000),
        "close_time": int((now + 200.0) * 1000),
    }
    audit = audit_5m_entry_freshness(
        candles_5m=[stale_decision, current_open],
        captured_at=now,
    )

    assert audit["state"] == "STALE"
    assert audit["decision_candle_age_seconds"] == pytest.approx(400.0, abs=0.002)
    assert hosted_paper_entry_freshness_allowed(audit, "SCALP") is False
    assert hosted_paper_entry_freshness_allowed(audit, "SWING") is False

    fresh_decision = {
        "open_time": int((now - 330.0) * 1000),
        "close_time": int((now - 30.0) * 1000),
    }
    fresh_current = {
        "open_time": int((now - 30.0) * 1000),
        "close_time": int((now + 270.0) * 1000),
    }
    fresh_audit = audit_5m_entry_freshness(
        candles_5m=[fresh_decision, fresh_current],
        captured_at=now,
    )
    assert hosted_paper_entry_freshness_allowed(fresh_audit, "SWING") is True


def test_hosted_swing_candidate_obeys_symbol_loss_cooldown():
    runner = _runner(FakeDatabase())
    lab = runner.labs["BYBIT"]
    try:
        losing = Position(
            position_id="bybit-recent-loss",
            symbol="ETHUSDT",
            side=PositionSide.LONG,
            status=PositionStatus.CLOSED,
            quantity=0.1,
            entry_price=100.0,
            current_price=99.0,
            stop_loss=95.0,
            take_profit=110.0,
            opened_at=time.time() - 3600.0,
            closed_at=time.time() - 60.0,
            realized_pnl=-1.0,
            entry_metadata={"trade_mode": "SWING"},
            metadata={"trade_mode": "SWING"},
        )
        lab.repository.add(losing)

        candidate = {
            "trade_mode": "SWING",
            "signal": "BUY",
            "score": 90,
            "swing_score": 90,
            "swing_signal": "BUY",
            "scalp_score": 20,
            "scalp_signal": "HOLD",
            "atr": 1.0,
            "ema100": 90.0,
        }
        ticker = {
            "lastPrice": 100.0,
            "bidPrice": 99.99,
            "askPrice": 100.01,
            "quoteVolume": 1_000_000.0,
            "received_at": time.time(),
        }
        now = time.time()
        fresh_five_minute = {
            "open_time": int((now - 330.0) * 1000),
            "close_time": int((now - 30.0) * 1000),
            "open": 99.0,
            "high": 101.0,
            "low": 98.0,
            "close": 100.0,
            "volume": 1000.0,
            "is_closed": True,
        }
        frames = {"5m": [fresh_five_minute], "15m": [], "1h": [], "4h": []}

        lab._try_entry("ETHUSDT", ticker, frames, candidate, "BULLISH")

        assert lab.entry_blocked["LOSS_COOLDOWN"] == 1
        eth_positions = lab.repository.get_by_symbol("ETHUSDT")
        assert [position.position_id for position in eth_positions] == [
            "bybit-recent-loss"
        ]
        assert all(position.status is PositionStatus.CLOSED for position in eth_positions)
    finally:
        runner.close()


def test_hosted_swing_keeps_main_strong_btc_crash_exception():
    from core.paper_risk_overlay import strong_bullish_btc_exception

    score = {
        "trade_mode": "SWING",
        "signal": "BUY",
        "score": 92,
        "swing_score": 92,
        "swing_signal": "BUY",
        "swing_reasons": ["EMA100_TREND"],
        "pattern_confirmed": True,
        "mtf_aligned_bullish": True,
    }
    assert strong_bullish_btc_exception(score) is True


def test_hosted_profit_protection_closes_position_before_exit_watchdog():
    runner = _runner(FakeDatabase())
    lab = runner.labs["OKX"]
    try:
        lab.runtime.update_market(
            "BTCUSDT",
            price=100.0,
            bid=99.99,
            ask=100.01,
            spread_percent=0.02,
            atr=1.0,
            volume_usdt=1_000_000.0,
            ema100=95.0,
        )
        position = lab.runtime.open_position(
            "BTCUSDT", 100.0, 95.0, trade_mode="SCALP"
        )
        assert position is not None
        position.highest_price = 110.0
        position.max_profit_percent = 10.0
        lab.repository.update(position)
        lab.stream.prices["BTCUSDT"] = 108.0

        lab._update_positions(time.time())

        closed = lab.repository.get(position.position_id)
        assert closed.status.name == "CLOSED"
        assert closed.exit_metadata["paper_profit_protection"] is True
        assert closed.exit_metadata["paper_profit_protection_detail"]["triggered"] is True
    finally:
        runner.close()



def _prepare_btc_recovery_scan(lab, now):
    lab.runtime.update_market(
        "BTCUSDT",
        price=100.0,
        bid=99.99,
        ask=100.01,
        spread_percent=0.02,
        atr=1.0,
        volume_usdt=1_000_000.0,
        ema100=95.0,
    )
    position = lab.runtime.open_position(
        "BTCUSDT", 100.0, 95.0, trade_mode="SCALP"
    )
    assert position is not None
    position.stop_loss = 99.5
    lab.repository.update(position)
    lab.stream.prices["BTCUSDT"] = 98.9
    lab.stream.histories[("BTCUSDT", "1h")] = [
        {
            "open_time": int((now - age - 3600.0) * 1000),
            "close_time": int((now - age) * 1000),
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 100.0,
            "is_closed": True,
            "received_at": now,
        }
        for age, close in ((180.0, 100.0), (120.0, 100.0), (60.0, 100.0))
    ]
    lab.latest_scores["BTCUSDT"] = {
        "swing_score": 85,
        "swing_signal": "BUY",
        "rsi5m": 40,
        "swing_reasons": ["EMA100_TREND"],
        "mtf_aligned_bullish": True,
    }
    lab.latest_score_observed_at["BTCUSDT"] = now - 5.0
    lab.runtime.run_exit_watchdog = lambda: None
    return position


def test_bybit_and_okx_persist_isolated_btc_recovery_scan_events():
    database = FakeDatabase()
    runner = _runner(database)
    try:
        now = time.time()
        for venue in ("BYBIT", "OKX"):
            lab = runner.labs[venue]
            position = _prepare_btc_recovery_scan(lab, now)
            lab._update_positions(now)

            recovered = lab.repository.get(position.position_id)
            assert recovered.status is PositionStatus.HOLD
            assert recovered.hold_reason == "BTC_RECOVERY_OVERLAY"
            assert recovered.stop_loss == pytest.approx(98.8)

            # The same position must produce a new, separately keyed scan event
            # on the next cycle rather than being deduplicated by position_id.
            lab._update_positions(now + 1.0)
            evidence_type = f"PAPER_LAB_SCAN_EVENT_{venue}_HOSTED_LAB"
            event_keys = [
                key for (kind, key) in database.rows if kind == evidence_type
            ]
            assert len(event_keys) == 2
            events = [lab.scan_events.get_by_identity(key) for key in event_keys]
            event = next(item for item in events if item["btc_recovery"]["applied"])
            assert event["venue"] == venue
            assert event["evaluation_status"] == "EVALUATED"
            assert event["position_id"] == position.position_id
            assert event["btc_score_age_seconds"] == pytest.approx(5.0)
            assert event["btc_feed"]["context_ready"] is True
            assert len(event["btc_feed"]["btc_1h_closed_candles"]) == 3
            assert event["btc_recovery"]["eligible"] is True
            assert event["btc_recovery"]["applied"] is True
            assert event["btc_recovery"]["emergency_stop"] == pytest.approx(98.8)
            assert event["part8_exit_watchdog"]["evaluated"] is True
            assert event["part8_exit_watchdog"]["position_status_after"] == "HOLD"
            assert event["part8_exit_watchdog"]["closed"] is False
            assert event["part8_exit_watchdog"]["skip_reason"] is None

        bybit_events = [
            payload for (kind, _key), payload in database.rows.items()
            if kind == "PAPER_LAB_SCAN_EVENT_BYBIT_HOSTED_LAB"
        ]
        okx_events = [
            payload for (kind, _key), payload in database.rows.items()
            if kind == "PAPER_LAB_SCAN_EVENT_OKX_HOSTED_LAB"
        ]
        assert len(bybit_events) == len(okx_events) == 2
        assert all(event["venue"] == "BYBIT" for event in bybit_events)
        assert all(event["venue"] == "OKX" for event in okx_events)
        assert {
            event["capture_id"] for event in bybit_events
        }.isdisjoint({
            event["capture_id"] for event in okx_events
        })
    finally:
        runner.close()


def test_btc_recovery_scan_event_marks_unavailable_btc_context_as_skipped():
    database = FakeDatabase()
    runner = _runner(database)
    try:
        now = time.time()
        lab = runner.labs["BYBIT"]
        position = _prepare_btc_recovery_scan(lab, now)
        lab._btc_crash_state = lambda _now: (False, False, None)

        lab._update_positions(now)

        unchanged = lab.repository.get(position.position_id)
        assert unchanged.status is PositionStatus.OPEN
        events = [
            payload for (kind, _key), payload in database.rows.items()
            if kind == "PAPER_LAB_SCAN_EVENT_BYBIT_HOSTED_LAB"
        ]
        assert len(events) == 1
        event = events[0]
        assert event["evaluation_status"] == "SKIPPED_BTC_CONTEXT_UNAVAILABLE"
        assert event["block_reason"] == "BTC_CONTEXT_UNAVAILABLE"
        assert event["btc_feed"]["context_ready"] is False
        assert event["btc_recovery"]["evaluated"] is False
        assert event["btc_recovery"]["eligible"] is False
        assert event["btc_recovery"]["applied"] is False
        assert event["part8_exit_watchdog"]["evaluated"] is True
        assert event["part8_exit_watchdog"]["closed"] is False
    finally:
        runner.close()


def test_btc_recovery_scan_event_records_actual_part8_stop_fill_result():
    database = FakeDatabase()
    runner = _runner(database)
    try:
        now = time.time()
        lab = runner.labs["BYBIT"]
        position = _prepare_btc_recovery_scan(lab, now)
        lab._btc_crash_state = lambda _now: (False, False, None)

        def simulated_part8_stop():
            current = lab.repository.get(position.position_id)
            decision = PositionExitDecision(
                True,
                PositionExitReason.STOP_LOSS,
                current.current_price,
                "simulated Part-8 stop decision for event-capture test",
            )
            lab.runtime.facade.execute_decision(position.position_id, decision)

        lab.runtime.run_exit_watchdog = simulated_part8_stop
        lab._update_positions(now)

        closed = lab.repository.get(position.position_id)
        assert closed.status is PositionStatus.CLOSED
        event = next(
            payload for (kind, _key), payload in database.rows.items()
            if kind == "PAPER_LAB_SCAN_EVENT_BYBIT_HOSTED_LAB"
        )
        part8 = event["part8_exit_watchdog"]
        assert part8["evaluated"] is True
        assert part8["closed"] is True
        assert part8["position_status_after"] == "CLOSED"
        assert part8["exit_reason"] == "STOP_LOSS"
        assert part8["exit_price"] == pytest.approx(99.5)
        assert part8["paper_stop_fill"] is True
        assert part8["paper_stop_price"] == pytest.approx(99.5)
        assert part8["paper_observed_price_at_trigger"] == pytest.approx(98.9)
        assert part8["paper_stop_reason"] == "STOP_LOSS"
        assert part8["skip_reason"] is None
    finally:
        runner.close()


def test_scan_event_persistence_failure_never_blocks_btc_recovery():
    runner = _runner(FakeDatabase())
    lab = runner.labs["BYBIT"]
    try:
        now = time.time()
        position = _prepare_btc_recovery_scan(lab, now)

        def fail_event_write(_records):
            raise OSError("diagnostic store unavailable")

        lab.scan_events.append_many = fail_event_write
        lab._update_positions(now)

        recovered = lab.repository.get(position.position_id)
        assert recovered.status is PositionStatus.HOLD
        assert recovered.hold_reason == "BTC_RECOVERY_OVERLAY"
        assert recovered.stop_loss == pytest.approx(98.8)
    finally:
        runner.close()


def test_hosted_lab_allows_opposite_lane_but_blocks_same_lane_position():
    runner = _runner(FakeDatabase())
    lab = runner.labs["BYBIT"]
    try:
        swing = Position(
            position_id="bybit-swing-position",
            symbol="ETHUSDT",
            side=PositionSide.LONG,
            status=PositionStatus.OPEN,
            quantity=0.1,
            entry_price=100.0,
            current_price=100.0,
            stop_loss=95.0,
            take_profit=110.0,
            entry_metadata={"trade_mode": "SWING"},
            metadata={"trade_mode": "SWING"},
        )
        lab.repository.add(swing)

        assert lab._active_trade_modes("ETHUSDT") == {"SWING"}
        assert lab._has_active_lane_position("ETHUSDT", "SWING") is True
        assert lab._has_active_lane_position("ETHUSDT", "SCALP") is False

        scalp = Position(
            position_id="bybit-scalp-position",
            symbol="ETHUSDT",
            side=PositionSide.LONG,
            status=PositionStatus.OPEN,
            quantity=0.1,
            entry_price=100.0,
            current_price=100.0,
            stop_loss=98.0,
            take_profit=104.0,
            entry_metadata={"trade_mode": "SCALP"},
            metadata={"trade_mode": "SCALP"},
        )
        lab.repository.add(scalp)

        assert lab._active_trade_modes("ETHUSDT") == {"SWING", "SCALP"}
        assert lab._has_active_lane_position("ETHUSDT", "SWING") is True
        assert lab._has_active_lane_position("ETHUSDT", "SCALP") is True
    finally:
        runner.close()


def test_hosted_lab_stop_fill_wrapper_records_stop_price_and_observed_price():
    runner = _runner(FakeDatabase())
    lab = runner.labs["OKX"]
    try:
        position = Position(
            position_id="okx-stop-fill-position",
            symbol="BTCUSDT",
            side=PositionSide.LONG,
            status=PositionStatus.OPEN,
            quantity=0.1,
            entry_price=100.0,
            current_price=94.0,
            stop_loss=95.0,
            take_profit=110.0,
            entry_metadata={"trade_mode": "SCALP"},
            metadata={"trade_mode": "SCALP"},
        )
        lab.repository.add(position)

        def fake_execute(position_id, decision):
            closed = lab.repository.get(position_id)
            closed.status = PositionStatus.CLOSED
            closed.closed_at = time.time()
            closed.exit_metadata["reason"] = decision.reason.name
            lab.repository.update(closed)
            return closed

        decision = PositionExitDecision(
            True,
            PositionExitReason.STOP_LOSS,
            94.0,
            "test stop",
        )
        result = lab._execute_decision_with_stop_fill(
            fake_execute,
            position.position_id,
            decision,
        )

        assert result.status is PositionStatus.CLOSED
        assert result.exit_metadata["paper_stop_fill"] is True
        assert result.exit_metadata["paper_stop_price"] == pytest.approx(95.0)
        assert result.exit_metadata["paper_observed_price_at_trigger"] == pytest.approx(94.0)
        assert result.exit_metadata["paper_stop_reason"] == "STOP_LOSS"
    finally:
        runner.close()



def test_hosted_lab_part6_sees_main_lane_caps_per_independent_account():
    runner = _runner(FakeDatabase())
    lab = runner.labs["BYBIT"]
    try:
        for index in range(15):
            lab.repository.add(Position(
                position_id=f"bybit-scalp-{index}",
                symbol=f"SCALP{index}USDT",
                side=PositionSide.LONG,
                status=PositionStatus.OPEN,
                quantity=0.1,
                entry_price=100.0,
                current_price=100.0,
                stop_loss=98.0,
                take_profit=104.0,
                entry_metadata={"trade_mode": "SCALP"},
                metadata={"trade_mode": "SCALP"},
            ))
        for index in range(10):
            lab.repository.add(Position(
                position_id=f"bybit-swing-{index}",
                symbol=f"SWING{index}USDT",
                side=PositionSide.LONG,
                status=PositionStatus.OPEN,
                quantity=0.1,
                entry_price=100.0,
                current_price=100.0,
                stop_loss=95.0,
                take_profit=110.0,
                entry_metadata={"trade_mode": "SWING"},
                metadata={"trade_mode": "SWING"},
            ))

        # Each manually seeded lifecycle record must have the matching
        # paper-owned asset quantity, just as a successful Paper BUY would.
        for position in lab.repository.get_open_positions():
            lab.runtime.execution_adapter.balance.assets[position.symbol] = (
                lab.runtime.execution_adapter.balance.assets.get(position.symbol, 0.0)
                + position.quantity
            )

        account = lab.runtime.portfolio_provider.snapshot()
        assert account.open_positions == 25
        assert account.scalp_open_positions == 15
        assert account.swing_open_positions == 10
        assert lab.runtime.risk_config.exposure.max_scalp_positions == 15
        assert lab.runtime.risk_config.exposure.max_swing_positions == 10
        assert lab.runtime.risk_config.exposure.max_open_positions == 25
        health = lab.snapshot()
        assert health["open_positions"] == 25
        assert health["open_scalp_positions"] == 15
        assert health["open_swing_positions"] == 10
        assert health["risk_limits"] == {
            "max_open_positions": 25,
            "max_scalp_positions": 15,
            "max_swing_positions": 10,
        }

        lab.runtime.update_market(
            "OVER_CAP_SCALP",
            price=100.0,
            bid=99.99,
            ask=100.01,
            spread_percent=0.02,
            atr=1.0,
            volume_usdt=1_000_000.0,
            ema100=95.0,
        )
        scalp_result = lab.runtime.open_position(
            "OVER_CAP_SCALP", 100.0, 98.0, trade_mode="SCALP"
        )
        assert scalp_result is None
        assert "MAX_OPEN_SCALP_POSITIONS" in str(
            lab.runtime.last_entry_diagnostics["OVER_CAP_SCALP"]["risk_reason"]
        )

        lab.runtime.update_market(
            "OVER_CAP_SWING",
            price=100.0,
            bid=99.99,
            ask=100.01,
            spread_percent=0.02,
            atr=1.0,
            volume_usdt=1_000_000.0,
            ema100=95.0,
        )
        swing_result = lab.runtime.open_position(
            "OVER_CAP_SWING", 100.0, 95.0, trade_mode="SWING"
        )
        assert swing_result is None
        assert "MAX_OPEN_SWING_POSITIONS" in str(
            lab.runtime.last_entry_diagnostics["OVER_CAP_SWING"]["risk_reason"]
        )
    finally:
        runner.close()

def test_main_hosted_venue_ticker_poller_defaults_to_low_egress_interval(monkeypatch):
    from core.hosted_paper_labs import _VenueLab

    monkeypatch.delenv("PAPER_HOSTED_LAB_TICKER_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.setenv("PAPER_HOSTED_LAB_TICKER_TRANSPORT", "REST_POLL")

    class TickerStream(FakeStream):
        def __init__(self):
            super().__init__("BYBIT", ["BTCUSDT"])
            self.websocket_ticker_enabled = None

        def set_ticker_websocket_enabled(self, enabled):
            self.websocket_ticker_enabled = bool(enabled)

        def publish_ticker(self, ticker, *, transport):
            return True

    class TickerClient:
        def fetch_ticker(self, symbol):
            return {"symbol": symbol, "lastPrice": 100.0}

    stream = TickerStream()
    lab = _VenueLab(
        venue="BYBIT",
        stream=stream,
        symbols=["BTCUSDT"],
        database_url=None,
        owns_stream=False,
        initial_cash=1000.0,
        fee_rate=0.001,
        warmup_client=TickerClient(),
        monitor_only=True,
    )
    try:
        assert lab.ticker_transport == "REST_POLL"
        assert lab._ticker_poller is not None
        assert lab._ticker_poller.interval_seconds == 30.0
        assert stream.websocket_ticker_enabled is False
        assert lab._ticker_poller.snapshot()["requests"] == 0
    finally:
        lab.close()


def test_main_hosted_venue_ticker_poller_preserves_explicit_interval_override(monkeypatch):
    from core.hosted_paper_labs import _VenueLab

    monkeypatch.setenv("PAPER_HOSTED_LAB_TICKER_POLL_INTERVAL_SECONDS", "15")
    monkeypatch.setenv("PAPER_HOSTED_LAB_TICKER_TRANSPORT", "REST_POLL")

    class TickerStream(FakeStream):
        def set_ticker_websocket_enabled(self, enabled):
            self.websocket_ticker_enabled = bool(enabled)

        def publish_ticker(self, ticker, *, transport):
            return True

    class TickerClient:
        def fetch_ticker(self, symbol):
            return {"symbol": symbol, "lastPrice": 100.0}

    lab = _VenueLab(
        venue="OKX",
        stream=TickerStream("OKX", ["BTCUSDT"]),
        symbols=["BTCUSDT"],
        database_url=None,
        owns_stream=False,
        initial_cash=1000.0,
        fee_rate=0.001,
        warmup_client=TickerClient(),
        monitor_only=True,
    )
    try:
        assert lab._ticker_poller is not None
        assert lab._ticker_poller.interval_seconds == 15.0
    finally:
        lab.close()

def test_btc_crash_guard_uses_latest_closed_candle_when_no_open_row_exists():
    runner = _runner(FakeDatabase())
    lab = runner.labs["BYBIT"]
    try:
        now = 1_720_000_000.0
        rows = [
            {
                "open_time": int((now - age - 3600.0) * 1000),
                "close_time": int((now - age) * 1000),
                "open": close,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 100.0,
                "is_closed": True,
                "received_at": now,
            }
            for age, close in ((180.0, 100.0), (120.0, 98.0), (60.0, 94.0))
        ]
        lab.stream.get_kline_history = lambda symbol, interval, limit: rows

        ready, crashing, drop = lab._btc_crash_state(now)

        assert ready is True
        assert crashing is True
        assert drop == pytest.approx(-6.0)
    finally:
        runner.close()


def test_btc_crash_guard_ignores_stale_unconfirmed_rows_inside_history():
    runner = _runner(FakeDatabase())
    lab = runner.labs["OKX"]
    try:
        now = 1_720_000_000.0
        rows = [
            {
                "open_time": int((now - age - 3600.0) * 1000),
                "close_time": int((now - age) * 1000),
                "open": close,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 100.0,
                "is_closed": is_closed,
                "received_at": now,
            }
            for age, close, is_closed in (
                (240.0, 100.0, True),
                (180.0, 80.0, False),
                (120.0, 98.0, True),
                (60.0, 97.0, True),
            )
        ]
        lab.stream.get_kline_history = lambda symbol, interval, limit: rows

        ready, crashing, drop = lab._btc_crash_state(now)

        assert ready is True
        assert crashing is True
        assert drop == pytest.approx(-3.0)
    finally:
        runner.close()

