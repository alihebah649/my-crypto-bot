from __future__ import annotations

import logging

import venue_paper_bot


class FakeTelegramResponse:
    def __init__(self, *, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {"ok": True}

    def json(self):
        return self._payload


def test_telegram_sender_uses_supported_token_and_chat_aliases(monkeypatch):
    calls = []
    monkeypatch.setenv("TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAMID", "test-chat")

    def fake_post(url, *, json, timeout):
        calls.append((url, json, timeout))
        return FakeTelegramResponse(payload={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr(venue_paper_bot.requests, "post", fake_post)

    assert venue_paper_bot._send_telegram_message("PAPER ONLY") is True
    assert calls == [
        (
            "https://api.telegram.org/bottest-token/sendMessage",
            {"chat_id": "test-chat", "text": "PAPER ONLY"},
            10,
        )
    ]


def test_telegram_sender_logs_api_rejection_without_logging_secret_values(
    monkeypatch, caplog
):
    monkeypatch.setenv("TOKEN", "do-not-log-this-token")
    monkeypatch.setenv("TELEGRAMID", "do-not-log-this-chat")

    def fake_post(_url, *, json, timeout):
        return FakeTelegramResponse(
            status_code=200,
            payload={"ok": False, "error_code": 400, "description": "chat not found"},
        )

    monkeypatch.setattr(venue_paper_bot.requests, "post", fake_post)

    with caplog.at_level(logging.ERROR):
        assert venue_paper_bot._send_telegram_message("PAPER ONLY") is False

    assert "chat not found" in caplog.text
    assert "do-not-log-this-token" not in caplog.text
    assert "do-not-log-this-chat" not in caplog.text


def test_startup_telegram_notification_identifies_the_standalone_venue(monkeypatch):
    sent = []
    monkeypatch.setattr(
        venue_paper_bot,
        "_send_telegram_message",
        lambda message: sent.append(message) or True,
    )

    assert venue_paper_bot._send_startup_telegram_notification("BYBIT") is True
    assert len(sent) == 1
    assert "BYBIT" in sent[0]
    assert "PAPER_ONLY" in sent[0]
    assert "لا يتم إرسال أوامر حقيقية" in sent[0]
