from __future__ import annotations

import logging

import httpx

from ..config import get_settings
from ..db import make_session_factory
from ..exchanges.registry import load_builtin
from .loop import Runner


def telegram(token: str, chat: str):
    def send(message: str) -> None:
        if token and chat:
            httpx.post(f"https://api.telegram.org/bot{token}/sendMessage",
                       json={"chat_id": chat, "text": f"autotrader: {message}"[:3500]}, timeout=10)

    return send


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = get_settings()
    s.check_mode()
    exchanges = load_builtin()
    runner = Runner(s, make_session_factory(s.database_url), exchanges,
                    notify=telegram(s.telegram_bot_token, s.telegram_chat_id))
    logging.getLogger("autotrader.runner").info("runner started: mode=%s exchanges=%s", s.mode, ",".join(exchanges))
    runner.run_forever()


if __name__ == "__main__":
    main()
