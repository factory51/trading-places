from __future__ import annotations

import logging

import httpx
from sqlalchemy.orm import sessionmaker

from .db import EventRow

log = logging.getLogger("autotrader")


class Alerter:
    """Writes every event to the log and the events table, and to Telegram
    when a bot token and chat id are configured."""

    def __init__(self, session_factory: sessionmaker | None = None, telegram_token: str = "", telegram_chat: str = ""):
        self.session_factory = session_factory
        self.telegram_token = telegram_token
        self.telegram_chat = telegram_chat
        self.sent: list[tuple[str, str]] = []

    def info(self, message: str) -> None:
        self._emit("info", message, notify=False)

    def alert(self, message: str) -> None:
        self._emit("alert", message, notify=True)

    def _emit(self, level: str, message: str, notify: bool) -> None:
        self.sent.append((level, message))
        log.log(logging.WARNING if level == "alert" else logging.INFO, message)
        if self.session_factory:
            with self.session_factory() as s:
                s.add(EventRow(level=level, message=message))
                s.commit()
        if notify and self.telegram_token and self.telegram_chat:
            try:
                httpx.post(
                    f"https://api.telegram.org/bot{self.telegram_token}/sendMessage",
                    json={"chat_id": self.telegram_chat, "text": f"autotrader: {message}"},
                    timeout=10,
                )
            except httpx.HTTPError:
                log.exception("telegram alert failed")
