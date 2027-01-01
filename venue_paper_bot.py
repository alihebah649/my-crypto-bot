"""Render entrypoint for one independent Bybit or OKX Paper bot."""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify

from core.postgres_evidence_store import database_url_from_env
from core.paper_database_archive_bootstrap import bootstrap_from_environment
from core.paper_database_archive_sync import start_paper_archive_sync_worker
from core.paper_database_rotation import (
    RotationDeployTriggered,
    prepare_database_rotation_before_bootstrap,
    start_paper_database_rotation_worker,
)
from core.paper_venue_forensic_report import build_venue_shadow_experiment_report
from core.paper_entry_outcome_forensics import build_compact_stop_loss_entry_diagnostics
from core.paper_structural_stop_comparison import build_structural_stop_comparison_report
from core.paper_price_action_pattern_reporting import build_price_action_pattern_report
from core.hosted_paper_lab_report import format_hosted_lab_daily_report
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
_REPORT_TIMEZONE = ZoneInfo(os.getenv("PAPER_REPORT_TIMEZONE", "Asia/Aden"))

_shadow_progress_last_date: str | None = None
_shadow_progress_last_attempt_at = 0.0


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


def _paper_loop_interval_seconds() -> float:
    try:
        configured_interval = float(os.getenv("PAPER_LOOP_SECONDS", "30"))
    except (TypeError, ValueError, OverflowError):
        configured_interval = float("nan")
    if not math.isfinite(configured_interval):
        logger.warning("PAPER_LOOP_SECONDS is invalid; using safe 30-second cycle interval")
        return 30.0
    return max(5.0, configured_interval)


def _paper_cycle_loop() -> None:
    global _last_cycle_at
    interval = _paper_loop_interval_seconds()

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





def _paper_local_analytics_response(days: int = 7):
    """Return a bounded summary computed inside this venue's own Render service."""
    if not 1 <= int(days) <= 90:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "INVALID_ANALYTICS_WINDOW",
        }), 400
    runtime = _runtime
    if runtime is None:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_BOT_NOT_READY",
        }), 503
    if runtime.runner.monitor_only:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_VENUE_EVIDENCE_UNAVAILABLE",
        }), 503

    store = runtime.lab.outcomes
    aggregate = getattr(store, "aggregate_outcomes_window", None)
    if not callable(aggregate):
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "COMPACT_ANALYTICS_UNAVAILABLE",
        }), 503
    try:
        report = aggregate(days=int(days))
        if getattr(store, "last_error", None) or not isinstance(report, dict):
            raise RuntimeError("PAPER_OUTCOME_AGGREGATE_READ_FAILED")
        payload = {
            "available": True,
            "mode": "PAPER_ONLY",
            "venue": str(_venue or runtime.venue).upper(),
            "window_days": int(days),
            "source": "LOCAL_RENDER_POSTGRES_AGGREGATE",
            "raw_trade_rows_exported": False,
            "raw_candle_rows_exported": False,
            "summary": report,
        }
        response = jsonify(payload)
        if len(response.get_data()) > 4096:
            return jsonify({
                "available": False,
                "mode": "PAPER_ONLY",
                "venue": _venue,
                "reason": "ANALYTICS_RESPONSE_EXCEEDS_4KB_BUDGET",
            }), 503
        response.headers["Cache-Control"] = "no-store"
        return response, 200
    except Exception as exc:
        logger.warning(
            "[PAPER-COMPACT-ANALYTICS] unavailable venue=%s error=%s",
            _venue,
            type(exc).__name__,
        )
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_OUTCOME_AGGREGATE_READ_FAILED",
            "error": type(exc).__name__,
        }), 503



def _paper_stop_loss_entry_diagnostics_response(days: int = 30):
    """Return bounded, venue-local entry-feature cohorts for stop-loss outcomes."""
    if not 1 <= int(days) <= 90:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "INVALID_DIAGNOSTICS_WINDOW",
        }), 400
    runtime = _runtime
    if runtime is None:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_BOT_NOT_READY",
        }), 503
    if runtime.runner.monitor_only:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_VENUE_EVIDENCE_UNAVAILABLE",
        }), 503

    outcomes_store = runtime.lab.outcomes
    captures_store = runtime.lab.entry_captures
    if not callable(getattr(outcomes_store, "read_time_range", None)):
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_OUTCOME_STORE_UNAVAILABLE",
        }), 503
    if not callable(getattr(captures_store, "read_by_payload_values", None)):
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "ENTRY_CAPTURE_SELECTIVE_READ_UNAVAILABLE",
        }), 503

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(days))
    start_text = start.isoformat()
    end_text = end.isoformat()
    try:
        # Read only closed outcomes in this venue's local Render Postgres.
        outcomes = outcomes_store.read_time_range(
            "closed_at_utc", start_text, end_text
        )
        if getattr(outcomes_store, "last_error", None):
            raise RuntimeError("PAPER_OUTCOME_READ_FAILED")
        position_ids = {
            str(row.get("position_id") or "").strip()
            for row in outcomes
            if isinstance(row, dict) and str(row.get("position_id") or "").strip()
        }
        # Fetch only entry captures referenced by the selected outcomes.
        captures = captures_store.read_by_payload_values("position_id", position_ids)
        if getattr(captures_store, "last_error", None):
            raise RuntimeError("ENTRY_CAPTURE_READ_FAILED")

        report = build_compact_stop_loss_entry_diagnostics(
            _venue or runtime.venue,
            outcomes,
            captures,
        )
        report.update({
            "window_days": int(days),
            "window_start_utc": start_text,
            "window_end_utc": end_text,
            "source": "LOCAL_RENDER_POSTGRES_LINKED_AGGREGATE",
        })
        response = jsonify(report)
        if len(response.get_data()) > 4096:
            return jsonify({
                "available": False,
                "mode": "PAPER_ONLY",
                "venue": _venue,
                "reason": "DIAGNOSTICS_RESPONSE_EXCEEDS_4KB_BUDGET",
            }), 503
        response.headers["Cache-Control"] = "no-store"
        return response, 200
    except Exception as exc:
        logger.warning(
            "[PAPER-STOP-LOSS-ENTRY-DIAGNOSTICS] unavailable venue=%s error=%s",
            _venue,
            type(exc).__name__,
        )
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "STOP_LOSS_ENTRY_DIAGNOSTICS_READ_FAILED",
            "error": type(exc).__name__,
        }), 503


@app.get("/paper/analytics/stop-loss-entry-diagnostics")
def paper_stop_loss_entry_diagnostics_default():
    return _paper_stop_loss_entry_diagnostics_response(30)


@app.get("/paper/analytics/stop-loss-entry-diagnostics/<int:days>")
def paper_stop_loss_entry_diagnostics(days: int):
    return _paper_stop_loss_entry_diagnostics_response(days)


@app.get("/paper/analytics/summary")
def paper_compact_analytics_default():
    return _paper_local_analytics_response(7)


@app.get("/paper/analytics/summary/<int:days>")
def paper_compact_analytics(days: int):
    return _paper_local_analytics_response(days)


def _venue_daily_report_for_date(date_key: str) -> str:
    """Build a local-day financial report from this service's own venue store."""
    runtime = _runtime
    if runtime is None:
        raise RuntimeError("PAPER_BOT_NOT_READY")
    if runtime.runner.monitor_only:
        raise RuntimeError("PAPER_VENUE_EVIDENCE_UNAVAILABLE")

    try:
        local_start = datetime.strptime(date_key, "%Y-%m-%d").replace(
            tzinfo=_REPORT_TIMEZONE
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_DATE") from exc
    local_end = local_start + timedelta(days=1)
    start_utc = local_start.astimezone(timezone.utc).isoformat()
    end_utc = local_end.astimezone(timezone.utc).isoformat()

    store = runtime.lab.outcomes
    if not callable(getattr(store, "read_time_range", None)):
        raise RuntimeError("PAPER_VENUE_OUTCOME_STORE_UNAVAILABLE")
    outcomes = store.read_time_range("closed_at_utc", start_utc, end_utc)
    if getattr(store, "last_error", None):
        raise RuntimeError("PAPER_VENUE_OUTCOME_READ_FAILED")

    return format_hosted_lab_daily_report(
        _venue or runtime.venue,
        date_key,
        outcomes,
        paper_cash=runtime.lab.adapter.balance.cash,
        open_positions=len(runtime.lab.repository.get_open_positions()),
    )


@app.get("/paper/daily-report/<date_key>")
def paper_daily_close_report(date_key: str):
    """Read-only preview of this service's own Paper close report."""
    try:
        datetime.strptime(date_key, "%Y-%m-%d")
    except (TypeError, ValueError):
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "INVALID_DATE",
        }), 400

    try:
        report = _venue_daily_report_for_date(date_key)
    except Exception as exc:
        logger.exception(
            "[PAPER-VENUE-DAILY-REPORT] build failed venue=%s date=%s error=%s",
            _venue,
            date_key,
            type(exc).__name__,
        )
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "date": date_key,
            "reason": str(exc).split(":", 1)[0],
            "error": type(exc).__name__,
        }), 503

    return jsonify({
        "available": True,
        "mode": "PAPER_ONLY",
        "venue": _venue,
        "date": date_key,
        "report": report,
    }), 200


def _venue_daily_close_report_loop() -> None:
    """Send one daily close report from this independent venue service."""
    logger.info(
        "[PAPER-VENUE-DAILY-REPORT] scheduler started venue=%s timezone=%s",
        _venue,
        _REPORT_TIMEZONE,
    )
    report_date = datetime.now(_REPORT_TIMEZONE).date()
    last_attempt_at = 0.0
    while not _stop_event.is_set():
        try:
            today = datetime.now(_REPORT_TIMEZONE).date()
            if today > report_date:
                now = time.monotonic()
                if now - last_attempt_at >= 300.0:
                    date_key = report_date.isoformat()
                    last_attempt_at = now
                    try:
                        report = _venue_daily_report_for_date(date_key)
                        if _send_telegram_message(report):
                            logger.info(
                                "[PAPER-VENUE-DAILY-REPORT] sent venue=%s date=%s",
                                _venue,
                                date_key,
                            )
                            report_date += timedelta(days=1)
                            last_attempt_at = 0.0
                        else:
                            logger.warning(
                                "[PAPER-VENUE-DAILY-REPORT] Telegram send failed venue=%s date=%s",
                                _venue,
                                date_key,
                            )
                    except Exception:
                        logger.exception(
                            "[PAPER-VENUE-DAILY-REPORT] failed venue=%s date=%s",
                            _venue,
                            date_key,
                        )
        except Exception:
            logger.exception("Venue daily close report loop failed venue=%s", _venue)
        _stop_event.wait(30.0)


def _shadow_experiment_report_payload() -> dict:
    if _runtime is None or _runtime.runner.monitor_only:
        return {
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_VENUE_EVIDENCE_UNAVAILABLE",
        }
    try:
        return build_venue_shadow_experiment_report(
            _venue or "",
            _runtime.lab.outcomes,
            _runtime.lab.entry_captures,
            window_days=90,
        )
    except Exception as exc:
        logger.exception("[PAPER-SHADOW-EXPERIMENT-REPORT] failed venue=%s", _venue)
        return {
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": str(exc).split(":", 1)[0],
        }


def _structural_stop_comparison_report_payload() -> dict:
    """Read the standalone venue's paired stop evidence without advancing it."""
    runtime = _runtime
    if runtime is None:
        return {
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_BOT_NOT_READY",
        }
    if runtime.runner.monitor_only or runtime.coordinator is None:
        return {
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "STRUCTURAL_STOP_COMPARISON_DISABLED_IN_MONITOR_ONLY_MODE",
        }

    records = runtime.coordinator.read_all_records()
    payload = build_structural_stop_comparison_report(records)
    payload["current_service_venue"] = _venue
    payload["structural_stop_coordinator"] = runtime.coordinator.snapshot()
    return payload


def _price_action_pattern_report_payload() -> dict:
    runtime = _runtime
    if runtime is None:
        return {
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_BOT_NOT_READY",
        }
    if runtime.runner.monitor_only or runtime.pattern_runtime is None:
        return {
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_PRICE_ACTION_PATTERN_DISABLED_IN_MONITOR_ONLY_MODE",
        }
    records = runtime.pattern_runtime.read_all_records()
    payload = build_price_action_pattern_report(records)
    payload["current_service_venue"] = _venue
    payload["runtime"] = runtime.pattern_runtime.snapshot()
    payload["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
    return payload


def _emit_structural_stop_comparison_progress(payload: dict | None = None) -> None:
    """Log a bounded daily audit, including IDs of pending comparison watches."""
    try:
        report = payload or _structural_stop_comparison_report_payload()
        if not report.get("available"):
            logger.warning(
                "[PAPER-STRUCTURAL-STOP-DAILY-AUDIT] unavailable venue=%s reason=%s",
                _venue,
                report.get("reason", "UNKNOWN"),
            )
            return

        progress = report.get("sample_progress_by_venue_and_trade_mode") or {}
        sample_audit_fields = (
            "position_id",
            "source_capture_id",
            "symbol",
            "venue",
            "venue_mode",
            "trade_mode",
            "entry_capture_at_utc",
            "completed_at_utc",
            "classification",
            "atr_status",
            "structural_status",
            "atr_net_return_percent_after_estimated_fees",
            "structural_net_return_percent_after_estimated_fees",
            "structural_minus_atr_net_return_percent",
            "actual_paper_status",
            "actual_paper_exit_price",
            "actual_paper_exit_reason",
            "actual_paper_net_pnl_after_fees",
            "actual_paper_fees",
        )
        compact_progress = {
            key: {
                **{
                    field: value for field, value in cohort.items()
                    if field != "samples"
                },
                # A bounded list of the first 50 valid unique decisive pairs
                # makes every counted sample auditable by position ID.
                "completed_samples": [
                    {
                        field: sample.get(field)
                        for field in sample_audit_fields
                        if field in sample
                    }
                    for sample in (cohort.get("samples") or [])[:50]
                    if isinstance(sample, dict)
                ],
            }
            for key, cohort in progress.items()
        }
        # The response retains the full bounded list. Logs keep only the
        # newest 20 active records so a once-daily audit stays small.
        active = (report.get("active_positions") or [])[-20:]
        logger.warning(
            "[PAPER-STRUCTURAL-STOP-DAILY-AUDIT] %s",
            json.dumps(
                {
                    "venue": _venue,
                    "coverage": report.get("coverage"),
                    "comparison": report.get("comparison"),
                    "sample_progress_by_venue_and_trade_mode": compact_progress,
                    "active_positions": active,
                    "trading_logic_changed": False,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
    except Exception as exc:
        logger.exception(
            "[PAPER-STRUCTURAL-STOP-DAILY-AUDIT] failed venue=%s error=%s",
            _venue,
            type(exc).__name__,
        )


def _emit_shadow_experiment_progress(payload: dict) -> None:
    venue_report = (payload.get("venues") or {}).get(_venue or "", {})
    classification = venue_report.get("classification_shadow") or {}
    for rule_name, rule in sorted((classification.get("rules") or {}).items()):
        cohort = (rule.get("by_trade_mode") or {}).get("SCALP") or {}
        logger.warning(
            "[PAPER-CLASSIFICATION-SHADOW-PROGRESS] %s",
            json.dumps(
                {
                    "venue": _venue,
                    "rule": rule_name,
                    "trade_mode": "SCALP",
                    "completed": cohort.get("completed"),
                    "remaining": cohort.get("remaining"),
                    "sample_target": cohort.get("sample_target"),
                    "valid_unique_closed_positions": cohort.get("valid_unique_closed_positions"),
                    "excluded_positions": cohort.get("excluded_positions"),
                    "exclusion_reasons": cohort.get("exclusion_reasons"),
                    "by_classification": cohort.get("by_classification"),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )

    net_floor = venue_report.get("net_floor_sample_progress") or {}
    for trade_mode, cohort in sorted((net_floor.get("cohorts") or {}).items()):
        if trade_mode not in {"SCALP", "SWING"}:
            continue
        logger.warning(
            "[PAPER-NET-FLOOR-SAMPLE-PROGRESS] %s",
            json.dumps(
                {
                    "venue": _venue,
                    "trade_mode": trade_mode,
                    "completed": cohort.get("completed"),
                    "remaining": cohort.get("remaining"),
                    "sample_target": cohort.get("sample_target"),
                    "valid_unique_closed_positions": cohort.get("valid_unique_closed_positions"),
                    "excluded_positions": cohort.get("excluded_positions"),
                    "exclusion_reasons": cohort.get("exclusion_reasons"),
                    "by_status": cohort.get("by_status"),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )

    _emit_structural_stop_comparison_progress()


@app.get("/paper/forensic-entry-outcomes")
@app.get("/paper/shadow-experiment-progress")
def paper_shadow_experiment_progress():
    """Read-only linked outcomes and five-experiment progress for this venue."""
    payload = _shadow_experiment_report_payload()
    if not payload.get("available"):
        return jsonify(payload), 503
    _emit_shadow_experiment_progress(payload)
    return jsonify(payload), 200


@app.get("/paper/price-action-patterns")
def paper_price_action_patterns():
    """Read-only price-action pattern sample report for this standalone venue."""
    try:
        payload = _price_action_pattern_report_payload()
        if not payload.get("available"):
            return jsonify(payload), 503
        logger.info(
            "[PAPER-PRICE-ACTION-REPORT] venue=%s unique_events=%d completed=%d pending=%d cohorts=%d",
            _venue,
            int(payload.get("unique_pattern_events") or 0),
            int(payload.get("completed_directional_samples") or 0),
            int(payload.get("pending_watches") or 0),
            len(payload.get("cohorts") or []),
        )
        return jsonify(payload), 200
    except Exception as exc:
        logger.exception("Standalone price-action pattern report failed venue=%s", _venue)
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "PAPER_PRICE_ACTION_PATTERN_READ_FAILED",
            "error": type(exc).__name__,
        }), 503


@app.get("/paper/structural-stop-comparison")
def paper_structural_stop_comparison():
    """Read-only paired ATR/structural stop evidence for this standalone venue."""
    try:
        payload = _structural_stop_comparison_report_payload()
        if not payload.get("available"):
            return jsonify(payload), 503
        _emit_structural_stop_comparison_progress(payload)
        return jsonify(payload), 200
    except Exception as exc:
        logger.exception(
            "Standalone structural-stop comparison report failed venue=%s",
            _venue,
        )
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue": _venue,
            "reason": "STRUCTURAL_STOP_COMPARISON_READ_FAILED",
            "error": type(exc).__name__,
        }), 503

def _shadow_experiment_progress_loop() -> None:
    """Emit one bounded five-experiment progress snapshot per Asia/Aden day."""
    global _shadow_progress_last_date, _shadow_progress_last_attempt_at
    local_tz = ZoneInfo("Asia/Aden")
    while not _stop_event.is_set():
        try:
            today = datetime.now(local_tz).date().isoformat()
            now = time.time()
            if (
                today != _shadow_progress_last_date
                and now - _shadow_progress_last_attempt_at >= 900.0
            ):
                _shadow_progress_last_attempt_at = now
                payload = _shadow_experiment_report_payload()
                if payload.get("available"):
                    _emit_shadow_experiment_progress(payload)
                    _shadow_progress_last_date = today
                else:
                    logger.warning(
                        "[PAPER-SHADOW-EXPERIMENT-PROGRESS] unavailable venue=%s reason=%s",
                        _venue,
                        payload.get("reason", "UNKNOWN"),
                    )
        except Exception:
            logger.exception("[PAPER-SHADOW-EXPERIMENT-PROGRESS] daily snapshot failed venue=%s", _venue)
            _shadow_progress_last_attempt_at = time.time()
        _stop_event.wait(60.0)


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
        if not monitor_only:
            try:
                prepare_database_rotation_before_bootstrap(_venue)
            except RotationDeployTriggered:
                logger.warning(
                    "[PAPER-DB-ROTATION] replacement database configured; waiting for Render deploy venue=%s",
                    _venue,
                )
                return
            # Import the existing venue account/history before the new local
            # database is allowed to initialize an empty Paper account.
            bootstrap_from_environment(_venue, logger=logger)
        _runtime = SingleVenuePaperBotRuntime(
            venue=_venue,
            database_url=database_url,
            telegram_notifier=_send_telegram_message,
            monitor_only=monitor_only,
        )
        _runtime.start()
        if not monitor_only:
            _paper_archive_sync_worker = start_paper_archive_sync_worker(
                source_url=database_url,
                source_id=os.getenv("RENDER_SERVICE_ID", ""),
                logger=logger,
            )
            _paper_database_rotation_worker = start_paper_database_rotation_worker(
                _venue,
                logger=logger,
            )
            _send_startup_telegram_notification(_venue)
        threading.Thread(
            target=_paper_cycle_loop,
            daemon=True,
            name=f"{_venue.lower()}-paper-market-cycle",
        ).start()
        if not monitor_only:
            threading.Thread(
                target=_venue_daily_close_report_loop,
                daemon=True,
                name=f"{_venue.lower()}-daily-close-report",
            ).start()
            threading.Thread(
                target=_shadow_experiment_progress_loop,
                daemon=True,
                name=f"{_venue.lower()}-shadow-experiment-progress",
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
