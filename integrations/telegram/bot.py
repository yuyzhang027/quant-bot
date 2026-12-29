from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx


class TelegramBot:
    """
    Two-way Telegram integration for Quant Bot:
      - Outbound: rate-limited trade alerts, risk circuit-breaker warnings, and daily digests.
      - Inbound (strict allowlist): non-blocking command polling restricted exclusively to
        `TELEGRAM_CHAT_ID`. Unauthorized chat IDs are ignored.
    """

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        prefix: str = "QUANT-BOT",
        *,
        enable_commands: bool = True,
        logger: logging.Logger | None = None,
        error_cooldown_seconds: float = 300.0,
        timeout: float = 8.0,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self.prefix = prefix.upper()
        self.enable_commands = enable_commands
        self.logger = logger
        self.error_cooldown_seconds = error_cooldown_seconds
        self.timeout = timeout
        self._last_sent_by_key: dict[str, float] = {}
        self._last_update_id: int = 0

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.bot_token}/{method}"

    def send(self, message: str, throttle_key: str | None = None) -> bool:
        if not self.enabled:
            return False
        if throttle_key is not None:
            now = time.monotonic()
            prev = self._last_sent_by_key.get(throttle_key, 0.0)
            if (now - prev) < self.error_cooldown_seconds:
                return False
            self._last_sent_by_key[throttle_key] = now

        try:
            resp = httpx.post(
                self._api_url("sendMessage"),
                json={"chat_id": self.chat_id, "text": f"[{self.prefix}] {message}"},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            return True
        except Exception as exc:
            if self.logger:
                self.logger.warning("Telegram send failed: %s", exc)
            return False

    def is_authorized_chat(self, incoming_chat_id: str | int | None) -> bool:
        if not self.enabled or incoming_chat_id is None:
            return False
        return str(incoming_chat_id).strip() == self.chat_id

    def process_updates(
        self,
        updates: list[dict[str, Any]],
        handlers: dict[str, Callable[[], str]],
    ) -> list[tuple[str, str]]:
        """
        Pure dispatcher for Telegram update payloads (separated from HTTP for clean testing).
        Returns list of `(command, reply_text)` executed for authorized messages.
        """
        executed: list[tuple[str, str]] = []
        for upd in updates:
            uid = int(upd.get("update_id", 0))
            if uid >= self._last_update_id:
                self._last_update_id = uid + 1

            msg = upd.get("message") or upd.get("edited_message")
            if not isinstance(msg, dict):
                continue
            chat = msg.get("chat") or {}
            if not self.is_authorized_chat(chat.get("id")):
                if self.logger:
                    self.logger.warning("Ignored Telegram command from unauthorized chat.")
                continue

            raw_text = str(msg.get("text") or "").strip()
            if not raw_text.startswith("/"):
                continue
            cmd = raw_text.split()[0].split("@")[0].lower()

            if cmd == "/help":
                available = ", ".join(sorted(handlers.keys()))
                reply = f"Available commands: {available}"
            elif cmd in handlers:
                try:
                    reply = handlers[cmd]()
                except Exception as exc:
                    reply = f"Command {cmd} failed: {exc}"
            else:
                reply = f"Unknown command: {cmd}. Send /help for available commands."

            executed.append((cmd, reply))
        return executed

    def poll_commands(self, handlers: dict[str, Callable[[], str]]) -> list[str]:
        """Non-blocking command poll (`timeout=0`) safe to run inside the trading loop."""
        if not self.enabled or not self.enable_commands:
            return []
        try:
            params: dict[str, Any] = {"timeout": 0, "limit": 20}
            if self._last_update_id > 0:
                params["offset"] = self._last_update_id
            resp = httpx.get(
                self._api_url("getUpdates"),
                params=params,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            body = resp.json()
            if not body.get("ok"):
                return []
            updates = body.get("result", [])
        except Exception as exc:
            if self.logger:
                self.logger.warning("Telegram poll_commands failed: %s", exc)
            return []

        executed = self.process_updates(updates, handlers)
        handled_cmds: list[str] = []
        for cmd, reply in executed:
            self.send(reply)
            handled_cmds.append(cmd)
        return handled_cmds
