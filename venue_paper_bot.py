"""Render entrypoint for one independent Bybit or OKX Paper bot."""

from __future__ import annotations

import logging
import os
import threading
import time

import requests
from flask import Flask, jsonify

from core.postgres_evidence_store import database_url_from_env
from core.single_venue_bot import (
    SingleVenuePaperBotRuntime,
    apply_low_egress_defaults,
    normalize_venue,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("ShadowMain.SingleVenueEntrypoint")

app = Flask(__name__)
_runtime: SingleVenuePaperBotRuntime | None = None
_start_error: str | None = None
_stop_event = threading.Event()
_last_cycle_at: float | None = None
_venue: str | None = None


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _send_telegram_message(message: str) -> bool:
    """Use the shared Telegram bot/chat without polling Telegram updates."""
    token = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("TELEGRAM_TOKEN")
        or os.getenv("TOKEN")
    )
    chat_id = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAMID")
    if not token or not chat_id:
        missing = []
        if not token:
            missing.append("TOKEN")
        if not chat_id:
            missing.append("TELEGRAMID")
        logger.error(
            "Telegram sendMessage skipped: missing environment keys=%s",
            ",".join(missing),
        )
        return False
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=10,
        )
        if response.status_code != 200:
            logger.error("Telegram sendMessage returned HTTP %s", response.status_code)
            return False
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("ok", False):
            error_code = payload.get("error_code") if isinstance(payload, dict) else None
            description = payload.get("description") if isinstance(payload, dict) else None
            logger.error(
                "Telegram sendMessage rejected error_code=%s description=%s",
                error_code,
                str(description or "invalid Telegram response")[:160],
            )
            return False
        return True
    except Exception as exc:
        logger.warning("Telegram sendMessage failed error=%s", type(exc).__name__)
        return False


def _send_startup_telegram_notification(venue: str) -> bool:
    """Send one startup connectivity check when a standalone Paper bot is enabled."""
    message = (
        "✅ اتصال تنبيهات Telegram ناجح\n"
        f"الخدمة: {venue}\n"
        "الوضع: PAPER_ONLY\n"
        "لا يتم إرسال أوامر حقيقية."
    )
    delivered = _send_telegram_message(message)
    if delivered:
        logger.info("[TELEGRAM-STARTUP-CHECK] delivered venue=%s", venue)
    else:
        logger.error("[TELEGRAM-STARTUP-CHECK] not_delivered venue=%s", venue)
    return delivered


def _paper_cycle_loop() -> None:
    global _last_cycle_at
    try:
        interval = max(5.0, float(os.getenv("PAPER_LOOP_SECONDS", "30")))
    except (TypeError, ValueError):
        interval = 30.0

    while not _stop_event.is_set():
        started = time.monotonic()
        try:
            if _runtime is not None:
                _runtime.process_cycle()
                _last_cycle_at = time.time()
        except Exception:
            logger.exception("[SINGLE-VENUE-PAPER-BOT] cycle failed venue=%s", _venue)
        elapsed = time.monotonic() - started
        _stop_event.wait(max(1.0, interval - elapsed))


def _health_payload() -> dict:
    if _runtime is None:
        return {
            "available": False,
            "status": "STARTUP_FAILED" if _start_error else "STARTING",
            "venue": _venue,
            "mode": "PAPER_ONLY",
            "paper_only": True,
            "real_exchange_orders_submitted": False,
            "error": _start_error,
        }

    snapshot = _runtime.snapshot()
    return {
        "available": True,
        "status": "healthy",
        "service": "SINGLE_VENUE_PAPER_BOT",
        "venue": _venue,
        "mode": "MONITOR_ONLY" if snapshot.get("monitor_only") else "PAPER_ONLY",
        "paper_only": True,
        "real_exchange_orders_submitted": False,
        "last_cycle_age_seconds": (
            round(max(0.0, time.time() - _last_cycle_at), 3)
            if _last_cycle_at is not None else None
        ),
        "runner": snapshot,
    }


@app.get("/")
def home():
    return jsonify(_health_payload()), 200 if _runtime is not None else 503


@app.get("/healthz")
@app.get("/health/paper")
def health():
    """Render health check; never queries Neon or public exchange REST."""
    return jsonify(_health_payload()), 200 if _runtime is not None else 503


@app.get("/health/uptime")
def uptime():
    """Cheap UptimeRobot heartbeat; performs no database or exchange request."""
    return jsonify({
        "status": "alive",
        "venue": _venue,
        "mode": "PAPER_ONLY",
        "timestamp": int(time.time()),
    }), 200


@app.get("/paper/hosted-labs")
def hosted_labs():
    return jsonify(_health_payload()), 200 if _runtime is not None else 503


def main() -> None:
    global _runtime, _start_error, _venue
    _venue = normalize_venue(os.getenv("PAPER_VENUE", ""))
    apply_low_egress_defaults()

    # Monitor-only startup is deliberately database-free: its evidence stores
    # are disabled and it must not touch shared Neon while MAIN still owns this venue.
    # Durable Paper mode still requires the shared evidence database.
    monitor_only = not _bool_env("PAPER_HOSTED_LAB_ALLOW_ENTRIES", False)
    database_url = database_url_from_env()
    if not database_url and not monitor_only:
        raise RuntimeError("PAPER_EVIDENCE_DATABASE_URL (or DATABASE_URL) is required")
    try:
        _runtime = SingleVenuePaperBotRuntime(
            venue=_venue,
            database_url=database_url,
            telegram_notifier=_send_telegram_message,
            monitor_only=monitor_only,
        )
        _runtime.start()
        if not monitor_only:
            _send_startup_telegram_notification(_venue)
        threading.Thread(
            target=_paper_cycle_loop,
            daemon=True,
            name=f"{_venue.lower()}-paper-market-cycle",
        ).start()
        logger.info(
            "[SINGLE-VENUE-PAPER-BOT] HTTP service starting venue=%s monitor_only=%s "
            "ticker_transport=REST_POLL ticker_poll_interval_seconds=30",
            _venue,
            monitor_only,
        )
    except Exception as exc:
        _start_error = f"{type(exc).__name__}: {exc}"
        logger.exception("[SINGLE-VENUE-PAPER-BOT] startup failed venue=%s", _venue)
        raise

    try:
        app.run(
            host="0.0.0.0",
            port=int(os.getenv("PORT", "10000")),
            debug=False,
            use_reloader=False,
        )
    finally:
        _stop_event.set()
        if _runtime is not None:
            _runtime.close()


if __name__ == "__main__":
    main()
