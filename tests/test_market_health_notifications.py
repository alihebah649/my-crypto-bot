from core.market_health_notifications import should_notify_market_health


def _notify(previous: str, current: str, *, force: bool = False) -> bool:
    return should_notify_market_health(
        previous_state=previous,
        state=current,
        force=force,
    )


def test_startup_healthy_baseline_does_not_send_notification():
    assert _notify("UNKNOWN", "MARKET DATA UP") is False


def test_startup_warmup_outage_does_not_send_notification_or_arm_alerts():
    assert _notify("UNKNOWN", "MARKET DATA DOWN") is False
    assert _notify("UNKNOWN", "MARKET DATA DEGRADED") is False
    assert _notify("UNKNOWN", "MARKET DATA UP") is False


def test_main_bot_does_not_send_hourly_healthy_heartbeat():
    assert _notify("MARKET DATA UP", "MARKET DATA UP") is False


def test_transition_from_healthy_to_degraded_reports_outage():
    assert _notify("MARKET DATA UP", "MARKET DATA DEGRADED") is True


def test_changes_inside_one_outage_episode_do_not_repeat_alerts():
    assert _notify("MARKET DATA DEGRADED", "MARKET DATA DOWN") is False
    assert _notify("BINANCE RATE LIMIT 429", "MARKET DATA DOWN") is False


def test_full_recovery_after_outage_is_reported_once():
    assert _notify("MARKET DATA DOWN", "MARKET DATA UP") is True
    assert _notify("MARKET DATA UP", "MARKET DATA UP") is False


def test_return_to_degraded_is_not_reported_as_recovery():
    assert _notify("MARKET DATA DOWN", "MARKET DATA DEGRADED") is False


def test_forced_notification_is_preserved():
    assert _notify("MARKET DATA UP", "MARKET DATA UP", force=True) is True
