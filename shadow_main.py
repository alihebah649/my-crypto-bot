_MARKET_HEALTH_STATE = "UNKNOWN"
_MARKET_HEALTH_LOCK = threading.Lock()


def _market_health_notify(state: str, detail: str, *, force: bool = False) -> None:
    global _MARKET_HEALTH_STATE
    with _MARKET_HEALTH_LOCK:
        previous_state = _MARKET_HEALTH_STATE
        should_notify = _should_notify_market_health(
            previous_state=previous_state,
            state=state,
            force=force,
        )
        # Keep the observed state current even when an alert is suppressed;
        # recovery is measured against the latest state in the outage episode.
        _MARKET_HEALTH_STATE = state
        if not should_notify:
            return
    message = f"📡 PAPER MARKET HEALTH\nState: {state}\n{detail}\nPAPER ONLY"
    try:
        _legacy.send_telegram_message(message)
    except Exception:
        _legacy.logger.exception("Market health Telegram notification failed")


def _observe_market_health() -> None:
    guard_snapshot = _market_data_guard_snapshot()
    data_count = len(_legacy.latest_scores or {})
    symbol_count = len(TRADING_SYMBOLS)
    status_code = guard_snapshot.get("status_code")
    blocked = bool(guard_snapshot.get("blocked"))
    last_path = guard_snapshot.get("last_path") or ""
    retry_in = float(guard_snapshot.get("blocked_for_seconds", 0.0) or 0.0)

    try:
        active_venue, websocket_snapshot = _selected_venue_websocket_snapshot()
    except Exception as exc:  # pragma: no cover - health reporting must remain isolated
        active_venue = str(PAPER_VENUE_MODE or "UNKNOWN")
        websocket_snapshot = {
            "available": False,
            "connected": False,
            "event_stream_healthy": False,
            "reason": f"{type(exc).__name__}: {exc}",
        }
    summary = build_paper_market_health_summary(
        scored_symbol_count=data_count,
        symbol_count=symbol_count,
        local_kline_cache_entries=guard_snapshot.get("kline_cache_entries", 0),
        venue=active_venue,
        websocket_snapshot=websocket_snapshot,
    )

    # A previous rate-limit response remains diagnostic history after the
    # circuit reopens. Only report it as active while that provider's guard
    # is blocked; the label must match the active venue's actual guard.
    guard_alert_label = market_data_guard_alert_label(
        venue_mode=PAPER_VENUE_MODE,
        status_code=status_code,
        blocked=blocked,
    )
    if guard_alert_label and "RATE LIMIT" in guard_alert_label:
        _market_health_notify(
            guard_alert_label,
            f"Path: {last_path}\nRetry in: {retry_in:.0f}s\n{summary['detail']}",
        )
        return
    if blocked:
        _market_health_notify(
            guard_alert_label or "MARKET DATA CIRCUIT OPEN",
            f"Local protection is waiting; retry window: {retry_in:.0f}s\n{summary['detail']}",
        )
        return
    if data_count <= 0:
        _market_health_notify(
            "MARKET DATA DOWN",
            f"{summary['detail']}\nLast guard status: {status_code or 'none'}",
        )
        return
    _market_health_notify(summary["state"], summary["detail"])


def _binance_metrics_snapshot_safe() -> dict:
    if _binance_metrics is None:
        return {"available": False, "error": "instrumentation_module_unavailable"}
    try:
        snapshot = _binance_metrics.binance_metrics_snapshot()
        snapshot["available"] = True
        return snapshot
    except Exception as exc:  # pragma: no cover - defensive diagnostics path
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}


@app.get("/binance-metrics")
def _binance_metrics_endpoint():
    return jsonify(_binance_metrics_snapshot_safe()), 200


_BINANCE_METRICS_LAST_LOG_AT = 0.0
_BINANCE_METRICS_LOG_INTERVAL = 60.0


def _emit_binance_metrics_snapshot() -> None:
    global _BINANCE_METRICS_LAST_LOG_AT
    now = time.time()
    if now - _BINANCE_METRICS_LAST_LOG_AT < _BINANCE_METRICS_LOG_INTERVAL:
        return
    _BINANCE_METRICS_LAST_LOG_AT = now
    snapshot = _binance_metrics_snapshot_safe()
    path_counts = snapshot.get("path_counts", {})
    path_weight = snapshot.get("path_observed_weight_delta", {})
    print(
        "[BINANCE-METRICS-SNAPSHOT] "
        f"total={snapshot.get('total_requests_seen', 0)} "
        f"real={snapshot.get('real_outbound_requests', 0)} "
        f"synthetic={snapshot.get('synthetic_circuit_responses', 0)} "
        f"status={snapshot.get('status_counts', {})} "
        f"path_counts={path_counts} "
        f"path_weight_delta={path_weight} "
        f"weight_delta_sum={snapshot.get('observed_weight_delta_sum', 0)} "
        f"last_weight_1m={snapshot.get('last_weight_1m')}",
        flush=True,
    )


# Diagnostic-only runtime tracing. It wraps the already active fetch wrappers
# and records cache HIT/EXPIRED/MISS plus cache refreshes without changing
# return values, timings, thresholds, or trading decisions.
try:
    from core.market_data_runtime_trace import install as _install_market_data_runtime_trace
    _market_data_runtime_trace_snapshot = _install_market_data_runtime_trace(
        legacy=_legacy,
        kline_cache=_kline_cache,
        kline_cache_lock=_kline_cache_lock,
        kline_cache_ttl=_KLINE_CACHE_TTL,
    )

    # Bind diagnostics to the same active manager used by the runtime so
    # manager-controlled Kline refreshes are visible in MARKET-DATA-TRACE.
    _active_market_data_manager = getattr(_legacy, "market_data_manager", None)
    if _active_market_data_manager is not None:
        _legacy._market_data_runtime_trace_bind_manager(_active_market_data_manager)
except Exception as exc:  # pragma: no cover - diagnostic path must not break paper engine
    _legacy.logger.exception("Market-data runtime trace installation failed: %s", exc)
    _market_data_runtime_trace_snapshot = lambda: {"available": False, "error": str(exc)}


@app.get("/market-data-trace")
def _market_data_trace_endpoint():
    return jsonify(_market_data_runtime_trace_snapshot()), 200


def _market_health_loop() -> None:
    # Give the engine time to complete its first cycle before declaring a data
    # outage. Then sample once per minute; notifications remain transition/
    # heartbeat based, so this does not create Telegram spam.
    time.sleep(30.0)
    while True:
        try:
            _observe_market_health()
            _emit_binance_metrics_snapshot()
        except Exception:
            _legacy.logger.exception("Market health observer failed")
        time.sleep(60.0)


# Diagnostic-only thread liveness state. This does not control trading; it only
# exposes whether the background Paper engine thread is still alive.
_dual_mode_engine_thread: threading.Thread | None = None
_dual_mode_engine_thread_last_exit: dict[str, object] = {}


def _run_dual_mode_engine_thread() -> None:
    global _dual_mode_engine_thread_last_exit
    try:
        asyncio.run(_dual_mode_engine())
    except BaseException as exc:
        _dual_mode_engine_thread_last_exit = {
            "at": time.time(),
            "exception_type": type(exc).__name__,
            "exception": str(exc),
        }
        runtime.last_entry_diagnostics.setdefault("__paper_loop__", {})["thread_exception"] = dict(_dual_mode_engine_thread_last_exit)
        _legacy.logger.exception("Dual-mode market engine thread terminated unexpectedly")
        raise
    else:
        _dual_mode_engine_thread_last_exit = {
            "at": time.time(),
            "exception_type": None,
            "exception": None,
            "reason": "ASYNC_ENGINE_RETURNED",
        }
        runtime.last_entry_diagnostics.setdefault("__paper_loop__", {})["thread_exit"] = dict(_dual_mode_engine_thread_last_exit)
        _legacy.logger.error("Dual-mode market engine thread returned unexpectedly; trading loop is no longer running")


def _paper_engine_health_payload() -> dict:
    heartbeat = runtime.last_entry_diagnostics.get("__paper_loop__", {}) or {}
    payload = _paper_engine_health_snapshot(
        _dual_mode_engine_thread,
        heartbeat,
        max_age_seconds=120.0,
    )
    stream = globals().get("_binance_market_stream")
    if stream is not None and callable(getattr(stream, "snapshot", None)):
        try:
            payload["binance_websocket"] = stream.snapshot()
        except Exception as exc:
            payload["binance_websocket"] = {
                "available": False,
                "mode": "SHADOW_ONLY",
                "error": f"{type(exc).__name__}: {exc}",
            }
    with _binance_rest_ws_compare_lock:
        payload["binance_rest_ws_comparison"] = dict(_binance_rest_ws_last_comparison)
    payload["render_egress_diagnostics"] = _render_egress_snapshot()
    return payload


@app.after_request
def _capture_render_http_response(response):
    """Record response body bytes by route without retaining client data."""
    try:
        if getattr(response, "is_streamed", False):
            body_bytes = response.content_length
        else:
            body_bytes = response.calculate_content_length()
        _record_render_http_response(
            method=_flask_request.method,
            route=_flask_request.path,
            status_code=response.status_code,
            body_bytes=body_bytes,
            remote_addr=_flask_request.remote_addr,
            forwarded_for=_flask_request.headers.get("X-Forwarded-For"),
        )
    except Exception:
        # Telemetry must never change the API response or the Paper engine.
        pass
    return response


@app.get("/health/paper")
def _paper_engine_health():
    payload = _paper_engine_health_payload()
    status_code = 200 if payload["status"] == "ok" else 503
    return jsonify(payload), status_code


@app.get("/paper/runtime-memory")
def _paper_runtime_memory():
    """Read-only bounded-size runtime counters for diagnosing process memory growth."""
    try:
        payload = build_paper_runtime_memory_snapshot(runtime)
        payload["evidence"] = {
            "paper_outcome_logged_position_ids": len(_paper_outcome_evidence_logged_ids),
        }
        return jsonify(payload), 200
    except Exception as exc:  # diagnostics must never affect Paper execution
        _legacy.logger.exception("Paper runtime memory snapshot failed")
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "error": type(exc).__name__,
        }), 503


@app.get("/paper/entry-gate-summary")
def _paper_entry_gate_summary():
    """Small, read-only entry diagnostic; avoid the full evidence report/trace payload."""
    payload = build_paper_entry_gate_summary(
        _legacy.latest_scores,
        scalp_threshold=SCALP_SCORE_THRESHOLD,
        swing_threshold=SWING_SCORE_THRESHOLD,
        venue_mode=PAPER_VENUE_MODE,
        entry_diagnostics=runtime.last_entry_diagnostics,
    )
    payload["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
    return jsonify(payload), 200


@app.get("/paper/structural-stop-comparison")
def _paper_structural_stop_comparison_report():
    """Read-only paired ATR/structural stop evidence for Paper positions."""
    store = _paper_structural_stop_comparison_store
    venue_mode = str(PAPER_VENUE_MODE or "UNKNOWN").upper()
    if store is None:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue_mode": venue_mode,
            "reason": "STRUCTURAL_STOP_COMPARISON_STORE_UNAVAILABLE",
        }), 503
    try:
        records, source_record_counts = read_structural_stop_comparison_sources(
            main_store=store,
            hosted_coordinator=_hosted_paper_structural_stop_coordinator,
            venue_stores=_paper_structural_stop_comparison_venue_stores,
        )
        payload = build_structural_stop_comparison_report(records)
        payload["current_service_venue_mode"] = venue_mode
        payload["current_service_venue"] = _structural_stop_comparison_stream()[0]
        payload["hosted_lab_monitor"] = _hosted_paper_structural_stop_coordinator.snapshot()
        payload["source_record_counts"] = source_record_counts
        payload["aggregated_venues"] = ["MAIN", "BYBIT", "OKX"]
        _legacy.logger.warning(
            "[PAPER-STRUCTURAL-STOP-SAMPLE-PROGRESS] %s",
            json.dumps(
                {
                    "sample_progress_by_venue_and_trade_mode": {
                        key: {
                            field: value for field, value in cohort.items()
                            if field != "samples"
                        }
                        for key, cohort in (
                            payload.get("sample_progress_by_venue_and_trade_mode") or {}
                        ).items()
                    },
                    "coverage": payload.get("coverage"),
                    "comparison": payload.get("comparison"),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
        return jsonify(payload), 200
    except Exception as exc:
        _legacy.logger.exception("Structural-stop comparison report failed")
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "venue_mode": venue_mode,
            "reason": type(exc).__name__,
        }), 503


@app.get("/paper/shadow-evidence-report")
def _paper_shadow_evidence_report():
    """On-demand aggregate report for stop/recovery experiments; never an execution gate."""
    payload = _safe_paper_shadow_evidence_report_payload()
    return jsonify(payload), 200 if payload.get("available") else 503


@app.get("/paper/outcome-analysis")
def _paper_outcome_analysis():
    """Read-only aggregate analysis of closed Paper outcomes for this venue."""
    store = globals().get("_paper_outcome_store")
    venue_mode = str(globals().get("PAPER_VENUE_MODE", "UNKNOWN") or "UNKNOWN")
    if store is None or not callable(getattr(store, "read_all", None)):
        return jsonify({
            "available": False,
            "mode": "PAPER",
            "venue_mode": venue_mode,
            "reason": "PAPER_OUTCOME_STORE_UNAVAILABLE",
        }), 503
    try:
        records = store.read_all()
        if getattr(store, "last_error", None):
            _legacy.logger.error(
                "Paper outcome analysis read failed: %s",
                str(getattr(store, "last_error", "")).split(":", 1)[0],
            )
            return jsonify({
                "available": False,
                "mode": "PAPER",
                "venue_mode": venue_mode,
                "reason": "PAPER_OUTCOME_READ_FAILED",
            }), 503
        payload = build_paper_outcome_analysis(records)
        payload.update({
            "available": True,
            "mode": "PAPER",
            "venue_mode": venue_mode,
            "source": "Postgres PAPER_OUTCOME",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        })
        return jsonify(payload), 200
    except Exception as exc:  # keep a diagnostics endpoint from affecting Paper execution
        _legacy.logger.exception("Paper outcome aggregate analysis failed")
        return jsonify({
            "available": False,
            "mode": "PAPER",
            "venue_mode": venue_mode,
            "reason": "PAPER_OUTCOME_ANALYSIS_FAILED",
            "error": type(exc).__name__,
        }), 503




_PAPER_FORENSICS_WINDOW_DAYS = 90
_PAPER_FORENSICS_START_LOCK = threading.Lock()
_PAPER_FORENSICS_STARTED = False


def _paper_forensics_time_range() -> tuple[str, str]:
    end = datetime.now(timezone.utc)
    start = datetime.fromtimestamp(
        end.timestamp() - _PAPER_FORENSICS_WINDOW_DAYS * 24.0 * 60.0 * 60.0,
        tz=timezone.utc,
    )
    return start.isoformat(), end.isoformat()


def _read_forensic_evidence(store: Any, timestamp_field: str, start: str, end: str):
    if store is None or not callable(getattr(store, "read_time_range", None)):
        raise RuntimeError("EVIDENCE_STORE_UNAVAILABLE")
    rows = store.read_time_range(timestamp_field, start, end)
    if getattr(store, "last_error", None):
        raise RuntimeError("EVIDENCE_STORE_READ_FAILED")
    return rows


def _forensic_capture_id(outcome: Mapping[str, Any]) -> str:
    entry_v2 = outcome.get("entry_v2", {})
    entry_v2 = entry_v2 if isinstance(entry_v2, dict) else {}
    chain = outcome.get("entry_decision_chain", {})
    chain = chain if isinstance(chain, dict) else {}
    chain_v2 = chain.get("entry_v2", {})
    chain_v2 = chain_v2 if isinstance(chain_v2, dict) else {}
    brain = outcome.get("brain", {})
    brain = brain if isinstance(brain, dict) else {}
    return str(
        entry_v2.get("capture_id")
        or chain_v2.get("capture_id")
        or brain.get("capture_id")
        or ""
    ).strip()


def _build_linked_entry_outcome_forensics() -> dict[str, Any]:
    """Read closed outcomes first, then retrieve only their matching entry captures."""
    start, end = _paper_forensics_time_range()
    venues: dict[str, Any] = {}

    # MAIN's capture store can contain many candle windows. Do not use
    # read_all()/read_time_range() on that store: fetch only capture IDs
    # referenced by closed outcomes through its indexed identity key.
    main_capture_store = getattr(
        globals().get("_entry_v2_runtime_capture"),
        "capture_store",
        None,
    )
    try:
        main_outcomes = _read_forensic_evidence(
            globals().get("_paper_outcome_store"),
            "closed_at_utc",
            start,
            end,
        )
        main_capture_ids = {
            capture_id
            for outcome in main_outcomes
            if isinstance(outcome, dict)
            for capture_id in (_forensic_capture_id(outcome),)
            if capture_id
        }
        if main_capture_store is None or not callable(
            getattr(main_capture_store, "read_by_identity_keys", None)
        ):
            raise RuntimeError("MAIN_CAPTURE_SELECTIVE_READ_UNAVAILABLE")
        main_captures = main_capture_store.read_by_identity_keys(main_capture_ids)
        if getattr(main_capture_store, "last_error", None):
            raise RuntimeError("MAIN_CAPTURE_SELECTIVE_READ_FAILED")
        _legacy.logger.info(
            "[PAPER-FORENSICS] MAIN outcomes=%d referenced_capture_ids=%d matched_captures=%d",
            len(main_outcomes),
            len(main_capture_ids),
            len(main_captures),
        )
        venues["MAIN"] = build_linked_entry_outcome_analysis(
            "MAIN",
            main_outcomes,
            main_captures,
        )
        del main_outcomes
        del main_captures
    except Exception as exc:
        _legacy.logger.exception("MAIN linked entry/outcome forensics failed")
        venues["MAIN"] = {
            "available": False,
            "reason": str(exc).split(":", 1)[0],
        }

    runner = globals().get("_hosted_paper_lab_runner")
    for venue in ("BYBIT", "OKX"):
        lab = runner.labs.get(venue) if runner is not None else None
        temporary_stores: list[Any] = []
        outcomes_store = getattr(lab, "outcomes", None) if lab is not None else None
        capture_store = getattr(lab, "entry_captures", None) if lab is not None else None

        # The hosted labs have moved to independent Render services. Their
        # venue-scoped evidence types remain in the same Neon database, so the
        # aggregate MAIN report must read those namespaces directly when the
        # in-process runner is absent.
        if (
            outcomes_store is None
            or not callable(getattr(outcomes_store, "read_time_range", None))
            or capture_store is None
            or not callable(getattr(capture_store, "read_by_payload_values", None))
        ):
            if not _evidence_database_url:
                venues[venue] = {
                    "available": False,
                    "reason": "SHARED_PAPER_EVIDENCE_DATABASE_UNAVAILABLE",
                }
                continue
            outcomes_store = PostgresEvidenceStore(
                _evidence_database_url,
                evidence_type=f"PAPER_OUTCOME_{venue}_HOSTED_LAB",
                max_records=10_000,
            )
            capture_store = PostgresEvidenceStore(
                _evidence_database_url,
                evidence_type=f"ENTRY_V2_CAPTURE_{venue}_HOSTED_LAB",
                max_records=2_000,
            )
            temporary_stores.extend((outcomes_store, capture_store))

        try:
            venues[venue] = build_linked_venue_paper_report(
                venue,
                outcomes_store,
                capture_store,
                start_utc=start,
                end_utc=end,
            )
            coverage = venues[venue].get("coverage", {})
            _legacy.logger.info(
                "[PAPER-FORENSICS] %s source=VENUE_SCOPED_EVIDENCE "
                "outcomes=%s matched_captures=%s analyzed=%s",
                venue,
                coverage.get("outcome_records_read"),
                coverage.get("matched_closed_trades"),
                coverage.get("analyzed_closed_trades"),
            )
        except Exception as exc:
            _legacy.logger.exception("%s linked entry/outcome forensics failed", venue)
            venues[venue] = {
                "available": False,
                "reason": str(exc).split(":", 1)[0],
            }
        finally:
            for store in temporary_stores:
                try:
                    store.close()
                except Exception:
                    _legacy.logger.warning(
                        "Unable to close temporary forensic evidence store venue=%s",
                        venue,
                    )


    return {
        "available": all(
            isinstance(venues.get(venue), dict)
            and venues[venue].get("coverage") is not None
            for venue in ("MAIN", "BYBIT", "OKX")
        ),
        "mode": "PAPER_ONLY",
        "window_days": _PAPER_FORENSICS_WINDOW_DAYS,
        "window_start_utc": start,
        "window_end_utc": end,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "join_keys": {
            "MAIN": "entry_v2.capture_id -> ENTRY_V2_CAPTURE.capture_id (selective identity lookup)",
            "BYBIT": "PAPER_OUTCOME.position_id -> ENTRY_V2_CAPTURE.position_id (selective JSON payload lookup)",
            "OKX": "PAPER_OUTCOME.position_id -> ENTRY_V2_CAPTURE.position_id (selective JSON payload lookup)",
        },
        "venues": venues,
        "classification_shadow": {
            "sample_target_per_rule_venue_trade_mode": 50,
            "accounting": (
                "PAPER_OUTCOME.realized_pnl is already net of recorded fees; "
                "do not subtract fees again."
            ),
            "by_venue": {
                venue: report.get("classification_shadow", {})
                for venue, report in venues.items()
                if isinstance(report, dict) and report.get("classification_shadow")
            },
        },
        "net_floor_sample_progress": {
            "sample_target_per_venue_and_trade_mode": 50,
            "by_venue": {
                venue: report.get("net_floor_sample_progress", {})
                for venue, report in venues.items()
                if isinstance(report, dict) and report.get("net_floor_sample_progress")
            },
        },
        "safety": "READ_ONLY_DIAGNOSTICS_NO_STRATEGY_OR_EXECUTION_CHANGES",
        "capture_read_policy": "ONLY_ENTRY_CAPTURES_REFERENCED_BY_WINDOWED_CLOSED_OUTCOMES",
    }


def _emit_linked_entry_outcome_forensics_logs(payload: Mapping[str, Any]) -> None:
    """Emit bounded, independently readable log records instead of one huge JSON line."""
    headline = {
        key: payload.get(key)
        for key in (
            "available",
            "mode",
            "window_days",
            "window_start_utc",
            "window_end_utc",
            "generated_at_utc",
            "join_keys",
            "capture_read_policy",
            "safety",
        )
    }
    _legacy.logger.warning(
        "[PAPER-FORENSICS-HEADLINE] %s",
        json.dumps(headline, ensure_ascii=False, separators=(",", ":")),
    )

    for venue in ("MAIN", "BYBIT", "OKX"):
        report = payload.get("venues", {}).get(venue)
        if not isinstance(report, dict):
            continue
        coverage = report.get("coverage")
        overall = report.get("overall")
        if coverage is None:
            _legacy.logger.warning(
                "[PAPER-FORENSICS-UNAVAILABLE] %s %s",
                venue,
                json.dumps(report, ensure_ascii=False, separators=(",", ":")),
            )
            continue

        _legacy.logger.warning(
            "[PAPER-FORENSICS-VENUE] %s %s",
            venue,
            json.dumps(
                {"venue": venue, "coverage": coverage, "overall": overall},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )

        for mode, stats in sorted((report.get("by_trade_mode") or {}).items()):
            _legacy.logger.warning(
                "[PAPER-FORENSICS-MODE] %s %s",
                venue,
                json.dumps(
                    {"venue": venue, "trade_mode": mode, "stats": stats},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )

        net_floor_progress = report.get("net_floor_sample_progress") or {}
        for mode, cohort in sorted((net_floor_progress.get("cohorts") or {}).items()):
            _legacy.logger.warning(
                "[PAPER-NET-FLOOR-SAMPLE-PROGRESS] %s %s",
                venue,
                json.dumps(
                    {
                        "venue": venue,
                        "trade_mode": mode,
                        "sample_target": cohort.get("sample_target"),
                        "completed": cohort.get("completed"),
                        "remaining": cohort.get("remaining"),
                        "valid_unique_closed_positions": cohort.get("valid_unique_closed_positions"),
                        "excluded_positions": cohort.get("excluded_positions"),
                        "exclusion_reasons": cohort.get("exclusion_reasons"),
                        "by_status": cohort.get("by_status"),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )

        classification_shadow = report.get("classification_shadow") or {}
        for rule_name, rule in sorted((classification_shadow.get("rules") or {}).items()):
            for mode, cohort in sorted((rule.get("by_trade_mode") or {}).items()):
                _legacy.logger.warning(
                    "[PAPER-CLASSIFICATION-SHADOW-PROGRESS] %s %s",
                    venue,
                    json.dumps(
                        {
                            "venue": venue,
                            "rule": rule_name,
                            "trade_mode": mode,
                            "applicable": cohort.get("applicable"),
                            "sample_target": cohort.get("sample_target"),
                            "completed": cohort.get("completed"),
                            "remaining": cohort.get("remaining"),
                            "valid_unique_closed_positions": cohort.get("valid_unique_closed_positions"),
                            "excluded_positions": cohort.get("excluded_positions"),
                            "exclusion_reasons": cohort.get("exclusion_reasons"),
                            "by_classification": cohort.get("by_classification"),
                            "sample_rows_returned": len(cohort.get("samples") or []),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )

        for dimension in (
            "by_trade_mode_and_failed_gate",
            "by_trade_mode_and_score_band",
            "by_trade_mode_and_market_regime",
            "by_trade_mode_and_symbol_regime",
            "by_trade_mode_and_mtf_bias",
            "by_trade_mode_and_mtf_net_band",
            "by_trade_mode_and_volume_band",
            "by_trade_mode_and_rsi5m_band",
            "by_trade_mode_and_decision_evidence_source",
            "by_trade_mode_and_peak_gain_band",
            "by_trade_mode_and_paper_profit_protection",
            "by_trade_mode_and_profit_protection_shadow_status",
        ):
            groups = report.get(dimension) or {}
            for mode, members in sorted(groups.items()):
                for label, stats in sorted(members.items()):
                    _legacy.logger.warning(
                        "[PAPER-FORENSICS-SEGMENT] %s %s",
                        venue,
                        json.dumps(
                            {
                                "venue": venue,
                                "dimension": dimension,
                                "trade_mode": mode,
                                "segment": label,
                                "stats": stats,
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    )

        for dimension in (
            "by_close_reason",
            "by_paper_profit_protection_triggered",
            "by_entry_v2_shadow_approval",
            "by_market_regime_source",
        ):
            groups = report.get(dimension) or {}
            for label, stats in sorted(groups.items()):
                _legacy.logger.warning(
                    "[PAPER-FORENSICS-CROSSCHECK] %s %s",
                    venue,
                    json.dumps(
                        {
                            "venue": venue,
                            "dimension": dimension,
                            "segment": label,
                            "stats": stats,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )

        for sample_name in ("worst_trades", "best_trades", "losers_with_positive_net_favorable_excursion"):
            samples = report.get(sample_name) or []
            for index, sample in enumerate(samples, start=1):
                _legacy.logger.info(
                    "[PAPER-FORENSICS-SAMPLE] %s %s",
                    venue,
                    json.dumps(
                        {
                            "venue": venue,
                            "sample_type": sample_name,
                            "rank": index,
                            "trade": sample,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )


def _emit_linked_entry_outcome_forensics() -> None:
    try:
        payload = _build_linked_entry_outcome_forensics()
        _emit_linked_entry_outcome_forensics_logs(payload)
    except Exception:
        _legacy.logger.exception("Paper linked entry/outcome forensics emission failed")


def _start_linked_entry_outcome_forensics() -> None:
    """Run one bounded, read-only forensic snapshot after hosted labs start."""
    global _PAPER_FORENSICS_STARTED
    with _PAPER_FORENSICS_START_LOCK:
        if _PAPER_FORENSICS_STARTED:
            return
        _PAPER_FORENSICS_STARTED = True
    threading.Thread(
        target=_emit_linked_entry_outcome_forensics,
        daemon=True,
        name="paper-linked-entry-outcome-forensics",
    ).start()


@app.get("/paper/forensic-entry-outcomes")
def _paper_forensic_entry_outcomes():
    """Read-only joined evidence for MAIN, Bybit and OKX closed Paper trades."""
    payload = _build_linked_entry_outcome_forensics()
    status_code = 200 if payload.get("available") else 503
    _emit_linked_entry_outcome_forensics_logs(payload)
    return jsonify(payload), status_code


@app.get("/paper/precalibration-shadow-report")
def _paper_precalibration_shadow_report():
    """Read-only outcomes for prior-formula Scalp candidates that pass current downstream gates."""
    store = _paper_precalibration_shadow_store
    if store is None:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "reason": "PRECALIBRATION_SHADOW_TRACKER_DISABLED_OR_POSTGRES_UNAVAILABLE",
        }), 503
    try:
        records = store.read_all()
        if getattr(store, "last_error", None):
            raise RuntimeError("PRECALIBRATION_SHADOW_READ_FAILED")
        payload = build_precalibration_shadow_report(records)
        payload["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
        payload["persistent_store"] = store.summary()
        _legacy.logger.info(
            "[PAPER-PRECALIBRATION-SHADOW-REPORT] %s",
            json.dumps({
                "unique_candidate_count": payload["unique_candidate_count"],
                "watch_started": payload["watch_started"],
                "watch_active": payload["watch_active"],
                "watch_completed": payload["watch_completed"],
                "dispositions": payload["dispositions"],
                "outcomes": payload["outcomes"],
                "decisive_outcomes": payload["decisive_outcomes"],
                "sample_progress": {
                    key: value for key, value in payload["sample_progress"].items()
                    if key != "samples"
                },
                "net_profit_factor_after_estimated_fees": payload["net_profit_factor_after_estimated_fees"],
            }, ensure_ascii=False, separators=(",", ":")),
        )
        return jsonify(payload), 200
    except Exception as exc:
        _legacy.logger.exception("Pre-calibration Paper shadow report failed")
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "reason": "PRECALIBRATION_SHADOW_READ_FAILED",
            "error": type(exc).__name__,
        }), 503


@app.get("/paper/blocked-entry-shadow-report")
def _paper_blocked_entry_shadow_report():
    """Read-only counterfactual outcomes for the existing MAIN/SCALP Paper veto."""
    store = _paper_blocked_entry_shadow_store
    if store is None:
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "reason": "BLOCKED_ENTRY_SHADOW_TRACKER_DISABLED_OR_POSTGRES_UNAVAILABLE",
        }), 503
    try:
        records = store.read_all()
        if getattr(store, "last_error", None):
            raise RuntimeError("BLOCKED_ENTRY_SHADOW_READ_FAILED")
        starts = {
            str(row.get("source_capture_id") or ""): row
            for row in records
            if isinstance(row, dict) and row.get("record_type") == "START"
        }
        finals = [
            row for row in records
            if isinstance(row, dict) and row.get("record_type") == "FINAL"
        ]
        final_ids = {
            str(row.get("source_capture_id") or "")
            for row in finals
        }
        active = [
            row for key, row in starts.items()
            if key and key not in final_ids and str(row.get("status") or "") == "OBSERVING"
        ]
        final_by_id = {
            str(row.get("source_capture_id") or ""): row
            for row in finals
            if str(row.get("source_capture_id") or "")
        }
        unique_finals = list(final_by_id.values())
        counts = {}
        exclusions = {}
        decisive_statuses = {"TARGET_HIT", "STOP_HIT", "TIME_LIMIT_EXIT"}
        valid_finals = []
        for row in unique_finals:
            status = str(row.get("status") or "UNKNOWN").upper()
            counts[status] = counts.get(status, 0) + 1
            net_value = row.get("net_return_percent_after_estimated_fees")
            try:
                net_value = float(net_value) if net_value is not None else None
            except (TypeError, ValueError, OverflowError):
                net_value = None
            if status not in decisive_statuses:
                reason = status or "UNKNOWN"
                exclusions[reason] = exclusions.get(reason, 0) + 1
            elif net_value is None:
                exclusions["NET_RETURN_UNAVAILABLE"] = exclusions.get("NET_RETURN_UNAVAILABLE", 0) + 1
            else:
                valid_finals.append((row, net_value))
        sample_progress = {
            "venue": "MAIN",
            "market_data_source": "BINANCE",
            "trade_mode": "SCALP",
            "sample_target": 50,
            "completed": min(len(valid_finals), 50),
            "remaining": max(0, 50 - len(valid_finals)),
            "valid_unique_completed_watches": len(valid_finals),
            "additional_valid_watches_beyond_target": max(0, len(valid_finals) - 50),
            "pending_incomplete_watches": len(active),
            "excluded_final_records": sum(exclusions.values()),
            "exclusion_reasons": dict(sorted(exclusions.items())),
            "samples": [
                {
                    "source_capture_id": row.get("source_capture_id"),
                    "symbol": str(row.get("symbol") or "UNKNOWN").upper(),
                    "status": str(row.get("status") or "UNKNOWN").upper(),
                    "net_return_percent_after_estimated_fees": net_value,
                    "completed_at_utc": row.get("completed_at_utc"),
                    "blocked_reason": row.get("blocked_reason"),
                }
                for row, net_value in sorted(
                    valid_finals,
                    key=lambda item: str(item[0].get("completed_at_utc") or ""),
                )[:50]
            ],
        }
        payload = {
            "available": True,
            "mode": "PAPER_ONLY",
            "trial_name": _BLOCKED_ENTRY_SHADOW_TRIAL_NAME,
            "start_records": len(starts),
            "completed_records": len(finals),
            "active_records": len(active),
            "completed_by_status": counts,
            "sample_progress": sample_progress,
            "active": active,
            "recent_completed": finals[-50:],
            "model": {
                "path_source": "BINANCE_RELAY_WEBSOCKET_CLOSED_5M_CANDLES",
                "stop_target_source": "ENTRY_V2_CAPTURE",
                "horizon_closed_5m_bars": 24,
                "estimated_round_trip_fees": "2 x configured Paper fee rate",
                "spread_and_slippage": "NOT_INCLUDED",
                "same_candle_stop_and_target": "AMBIGUOUS_NOT_COUNTED_AS_WIN_OR_LOSS",
                "no_paper_positions_or_orders_are_created": True,
            },
        }
        _legacy.logger.info(
            "[PAPER-BLOCKED-ENTRY-SHADOW-REPORT] %s",
            json.dumps({
                "start_records": payload["start_records"],
                "completed_records": payload["completed_records"],
                "active_records": payload["active_records"],
                "completed_by_status": counts,
                "sample_progress": {
                    key: value for key, value in sample_progress.items()
                    if key != "samples"
                },
            }, ensure_ascii=False, separators=(",", ":")),
        )
        return jsonify(payload), 200
    except Exception as exc:
        _legacy.logger.exception("Blocked-entry Paper shadow report failed")
        return jsonify({
            "available": False,
            "mode": "PAPER_ONLY",
            "reason": "BLOCKED_ENTRY_SHADOW_READ_FAILED",
            "error": type(exc).__name__,
        }), 503




_binance_rest_ws_compare_lock = threading.RLock()
_binance_rest_ws_last_comparison: dict[str, object] = {
    "status": "NOT_RUN",
    "symbol": None,
    "interval": None,
    "open_time": None,
    "max_abs_diff": None,
    "fields_match": None,
}
_binance_rest_ws_compare_index = 0
_BINANCE_REST_WS_COMPARE_INTERVALS = ("5m", "15m", "1h", "4h")


def _binance_rest_candles_for_compare(
    symbol: str,
    interval: str,
) -> tuple[list[dict], float | None]:
    """Read an existing cached REST snapshot without issuing a REST request.

    The main relay/WebSocket mode deliberately avoids a cold-start REST seed
    so it does not create a request burst against an IP already rate-limited by
    Binance. When no cached REST snapshot exists, the comparator must report
    that limitation rather than calling the REST window empty.
    """
    manager = getattr(_legacy, "market_data_manager", None)
    cache = getattr(manager, "cache", None)
    if manager is None or cache is None:
        return [], None

    upper_symbol = str(symbol).upper()
    interval_name = str(interval)
    limit = 150 if interval_name == "15m" else 60
    key = f"{interval_name}:{upper_symbol}:{limit}"

    try:
        # Diagnostic comparison must inspect the available cache snapshot even
        # when its normal entry TTL has expired. The snapshot timestamp is then
        # used by compare_rest_ws_candle() to distinguish a pre-close snapshot
        # from a valid historical closed-candle comparison.
        snapshot = cache.get(key)
        from core.binance_rest_ws_comparison import normalize_cached_rest_snapshot
        return normalize_cached_rest_snapshot(snapshot)
    except Exception:
        return [], None


def _binance_rest_ws_compare_once(symbol: str, interval: str) -> None:
    global _binance_rest_ws_last_comparison
    stream = globals().get("_binance_market_stream")
    if stream is None or not callable(getattr(stream, "get_latest_kline", None)):
        return

    try:
        rest_candles, rest_snapshot_fetched_at = _binance_rest_candles_for_compare(symbol, interval)
        get_closed = getattr(stream, "get_latest_closed_kline", None)
        ws_candle = get_closed(symbol, interval) if callable(get_closed) else stream.get_latest_kline(symbol, interval)
        result = compare_rest_ws_candle(
            rest_candles,
            ws_candle,
            rest_snapshot_fetched_at=rest_snapshot_fetched_at,
            rest_snapshot_available=(
                rest_snapshot_fetched_at is not None or bool(rest_candles)
            ),
        )
        result.update(
            {
                "symbol": str(symbol).upper(),
                "interval": str(interval),
                "checked_at": time.time(),
            }
        )
        _legacy.logger.info(
            "[BINANCE-REST-WS-COMPARE] symbol=%s interval=%s status=%s "
            "open_time=%s fields_match=%s max_abs_diff=%s",
            result.get("symbol"),
            result.get("interval"),
            result.get("status"),
            result.get("open_time"),
            result.get("fields_match"),
            result.get("max_abs_diff"),
        )
        if result.get("status") == "DIVERGENCE":
            _legacy.logger.info(
                "[BINANCE-REST-WS-COMPARE-DIFF] symbol=%s interval=%s field_abs_diff=%s "
                "rest_snapshot_fetched_at=%s ws_close_time=%s",
                result.get("symbol"),
                result.get("interval"),
                result.get("field_abs_diff"),
                result.get("rest_snapshot_fetched_at"),
                result.get("ws_close_time"),
            )
    except Exception as exc:
        result = {
            "status": "ERROR",
            "symbol": str(symbol).upper(),
            "interval": str(interval),
            "error": f"{type(exc).__name__}: {exc}",
            "checked_at": time.time(),
        }
        _legacy.logger.warning(
            "[BINANCE-REST-WS-COMPARE] symbol=%s interval=%s status=ERROR error=%s",
            symbol,
            interval,
            result["error"],
        )

    with _binance_rest_ws_compare_lock:
        _binance_rest_ws_last_comparison = dict(result)


def _binance_rest_ws_compare_loop() -> None:
    global _binance_rest_ws_compare_index
    compare_symbols = tuple(TRADING_SYMBOLS)
    if not compare_symbols:
        return

    while True:
        try:
            symbol_index = _binance_rest_ws_compare_index // len(_BINANCE_REST_WS_COMPARE_INTERVALS)
            interval_index = _binance_rest_ws_compare_index % len(_BINANCE_REST_WS_COMPARE_INTERVALS)
            symbol = compare_symbols[symbol_index % len(compare_symbols)]
            interval = _BINANCE_REST_WS_COMPARE_INTERVALS[interval_index]
            _binance_rest_ws_compare_once(symbol, interval)
            _binance_rest_ws_compare_index = (_binance_rest_ws_compare_index + 1) % (
                len(compare_symbols) * len(_BINANCE_REST_WS_COMPARE_INTERVALS)
            )
        except Exception:
            _legacy.logger.exception("Binance REST vs WebSocket comparison loop failed")
        time.sleep(60.0)


def _selected_venue_websocket_snapshot() -> tuple[str, dict[str, object]]:
    """Return health for the configured venue only; never substitute Binance in a lab."""
    mode = str(globals().get("PAPER_VENUE_MODE", "MIXED") or "MIXED").upper()
    venue, stream_name = {
        "OKX_ONLY_LAB": ("OKX", "_okx_market_stream"),
        "BYBIT_ONLY_LAB": ("BYBIT", "_bybit_market_stream"),
        "BINANCE_ONLY_LAB": ("BINANCE", "_binance_market_stream"),
        "MIXED": ("BINANCE", "_binance_market_stream"),
    }.get(mode, ("UNKNOWN", ""))

    stream = globals().get(stream_name) if stream_name else None
    snapshot_method = getattr(stream, "snapshot", None)
    if not callable(snapshot_method):
        return venue, {
            "available": False,
            "connected": False,
            "event_stream_healthy": False,
            "venue_mode": mode,
            "reason": "SELECTED_VENUE_STREAM_UNAVAILABLE",
        }
    snapshot = snapshot_method()
    return venue, dict(snapshot) if isinstance(snapshot, dict) else {
        "available": False,
        "connected": False,
        "event_stream_healthy": False,
        "venue_mode": mode,
        "reason": "INVALID_HEALTH_SNAPSHOT",
    }


def _venue_websocket_health_loop() -> None:
    while True:
        try:
            venue, snapshot = _selected_venue_websocket_snapshot()
            if venue == "OKX":
                _legacy.logger.info(
                    "[OKX-WS-HEALTH] connected=%s public_connected=%s business_connected=%s "
                    "healthy=%s streams=%s kline_coverage=%s/%s ticker_coverage=%s/%s "
                    "events=%s closed_kline=%s reconnects=%s parse_errors=%s "
                    "last_event_age=%s last_error=%s",
                    snapshot.get("connected"),
                    snapshot.get("public_connected"),
                    snapshot.get("business_connected"),
                    snapshot.get("event_stream_healthy"),
                    snapshot.get("stream_count"),
                    snapshot.get("symbols_with_latest_kline"),
                    snapshot.get("expected_kline_streams"),
                    snapshot.get("tickers_with_latest"),
                    snapshot.get("expected_tickers"),
                    snapshot.get("events_total"),
                    snapshot.get("closed_kline_events"),
                    snapshot.get("reconnects"),
                    snapshot.get("parse_errors"),
                    snapshot.get("last_event_age_seconds"),
                    snapshot.get("last_error"),
                )
            else:
                _legacy.logger.info(
                    "[%s-WS-HEALTH] mode=%s transport=%s available=%s connected=%s healthy=%s streams=%s "
                    "kline_coverage=%s/%s kline_by_interval=%s missing_kline=%s "
                    "ticker_coverage=%s/%s missing_tickers=%s events=%s closed_kline=%s "
                    "reconnects=%s parse_errors=%s last_event_age=%s last_error=%s",
                    venue,
                    snapshot.get("venue_mode", globals().get("PAPER_VENUE_MODE", "MIXED")),
                    snapshot.get("transport", "BINANCE_DIRECT" if venue == "BINANCE" else "NATIVE"),
                    snapshot.get("available", True),
                    snapshot.get("connected"),
                    snapshot.get("event_stream_healthy"),
                    snapshot.get("stream_count"),
                    snapshot.get("symbols_with_latest_kline"),
                    snapshot.get("expected_kline_streams"),
                    snapshot.get("kline_coverage_by_interval", {}),
                    snapshot.get("missing_kline_series", [])[:8],
                    snapshot.get("tickers_with_latest"),
                    snapshot.get("expected_tickers"),
                    snapshot.get("missing_ticker_symbols", [])[:8],
                    snapshot.get("events_total"),
                    snapshot.get("closed_kline_events"),
                    snapshot.get("reconnects"),
                    snapshot.get("parse_errors"),
                    snapshot.get("last_event_age_seconds"),
                    snapshot.get("last_error"),
                )
        except Exception:
            _legacy.logger.exception("Selected venue WebSocket health logger failed")
        time.sleep(60.0)


# Backward-compatible name for existing imports/tests.
def _binance_websocket_health_loop() -> None:
    _venue_websocket_health_loop()


def _paper_engine_thread_watchdog() -> None:
    while True:
        try:
            thread = _dual_mode_engine_thread
            alive = bool(thread is not None and thread.is_alive())
            heartbeat = runtime.last_entry_diagnostics.setdefault("__paper_loop__", {})
            heartbeat["thread_alive"] = alive
            heartbeat["thread_watchdog_at"] = time.time()
            if not alive and thread is not None:
                heartbeat["thread_failure_detected_at"] = time.time()
                heartbeat["thread_last_exit"] = dict(_dual_mode_engine_thread_last_exit)
                _legacy.logger.error(
                    "PAPER ENGINE WATCHDOG: dual-mode engine thread is NOT ALIVE last_exit=%s",
                    _dual_mode_engine_thread_last_exit,
                )
        except Exception:
            _legacy.logger.exception("Paper engine thread watchdog failed")
        time.sleep(30.0)


if __name__ == "__main__":
    _start_linked_entry_outcome_forensics()
    threading.Thread(target=_legacy._daily_report_loop, daemon=True, name="paper-daily-report").start()
    threading.Thread(target=_hosted_lab_daily_report_loop, daemon=True, name="hosted-lab-daily-reports").start()
    threading.Thread(target=_market_health_loop, daemon=True, name="paper-market-health").start()
    _dual_mode_engine_thread = threading.Thread(
        target=_run_dual_mode_engine_thread,
        daemon=True,
        name="dual-mode-market-engine",
    )
    _dual_mode_engine_thread.start()
    threading.Thread(
        target=_paper_engine_thread_watchdog,
        daemon=True,
        name="paper-engine-thread-watchdog",
    ).start()
    threading.Thread(
        target=_venue_websocket_health_loop,
        daemon=True,
        name="venue-websocket-health",
    ).start()
    threading.Thread(
        target=_binance_rest_ws_compare_loop,
        daemon=True,
        name="binance-rest-ws-compare",
    ).start()
    _legacy.run_flask()