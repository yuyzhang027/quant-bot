from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from integrations.publisher.static_site import StaticMetricsPublisher
from integrations.telegram.bot import TelegramBot


def test_telegram_bot_rate_limiting_and_disabled_mode() -> None:
    disabled = TelegramBot("", "", "QB")
    assert not disabled.enabled
    assert disabled.send("hello") is False

    bot = TelegramBot("tok", "123456", "QB", error_cooldown_seconds=60.0)
    assert bot.enabled
    with patch("integrations.telegram.bot.httpx.post") as mock_post:
        mock_post.return_value = httpx.Response(
            200,
            json={"ok": True},
            request=httpx.Request("POST", "https://api.telegram.org/bottok/sendMessage"),
        )
        assert bot.send("err 1", throttle_key="net_err") is True
        assert bot.send("err 2", throttle_key="net_err") is False
        assert mock_post.call_count == 1


def test_telegram_bot_strict_chat_id_allowlist_and_commands() -> None:
    bot = TelegramBot("tok", "999888", "QB")
    state = {"paused": False}

    def _pause() -> str:
        state["paused"] = True
        return "PAUSED"

    handlers = {
        "/status": lambda: "OK_STATUS",
        "/pause": _pause,
    }
    updates = [
        # Unauthorized attacker trying to pause trading -> MUST BE IGNORED
        {"update_id": 10, "message": {"chat": {"id": 111222}, "text": "/pause"}},
        # Authorized user requesting status & pause
        {"update_id": 11, "message": {"chat": {"id": 999888}, "text": "/status"}},
        {"update_id": 12, "message": {"chat": {"id": 999888}, "text": "/pause@myquantbot"}},
        {"update_id": 13, "message": {"chat": {"id": 999888}, "text": "/help"}},
    ]
    executed = bot.process_updates(updates, handlers)
    assert len(executed) == 3
    assert executed[0] == ("/status", "OK_STATUS")
    assert executed[1] == ("/pause", "PAUSED")
    assert executed[2][0] == "/help" and "/status" in executed[2][1]
    assert state["paused"] is True


def test_static_metrics_publisher_writes_sanitized_and_blocks_secrets(tmp_path: Path) -> None:
    out_file = tmp_path / "public" / "live_metrics.json"
    pub = StaticMetricsPublisher(out_file)

    clean_payload = {
        "meta": {"version": "0.1.0", "mode": "paper"},
        "summary": {"equity_usd": 102.5, "total_return_pct": 2.5},
    }
    written = pub.publish(clean_payload, push_git=False)
    assert written == out_file
    assert json.loads(out_file.read_text(encoding="utf-8"))["summary"]["equity_usd"] == 102.5

    leaky_payload = {
        "meta": {"version": "0.1.0"},
        "api_secret": "super_secret_value",
    }
    with pytest.raises(ValueError, match="Forbidden field"):
        pub.publish(leaky_payload, push_git=False)


def test_direct_git_push_cannot_bypass_delay(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="disabled"):
        StaticMetricsPublisher(tmp_path / "out").publish({}, push_git=True)
    assert not (tmp_path / "out").exists()
