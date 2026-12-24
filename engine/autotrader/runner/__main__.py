from __future__ import annotations

import logging
import time

from ..alerts import Alerter
from ..config import get_settings
from ..data.sources import CachedBars
from ..db import make_session_factory
from ..risk.guard import RiskGuard, RiskLimits
from ..strategies.library import make_strategy
from .loop import Runner


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("autotrader.runner")
    s = get_settings()
    s.check_mode()

    if not s.alpaca_paper_key or not s.alpaca_paper_secret:
        log.warning("No Alpaca paper keys in .env. Add ALPACA_PAPER_KEY / ALPACA_PAPER_SECRET and restart the runner.")
        while True:
            time.sleep(3600)

    from ..brokers.alpaca_paper import AlpacaBars, AlpacaPaperBroker

    sf = make_session_factory(s.database_url)
    alerter = Alerter(sf, s.telegram_bot_token, s.telegram_chat_id)
    runner = Runner(
        settings=s,
        broker=AlpacaPaperBroker(s.alpaca_paper_key, s.alpaca_paper_secret),
        bars=CachedBars(AlpacaBars(s.alpaca_paper_key, s.alpaca_paper_secret, s.alpaca_data_feed), s.data_dir),
        strategy=make_strategy(s.strategy),
        guard=RiskGuard(RiskLimits.from_settings(s)),
        alerter=alerter,
        session_factory=sf,
    )
    alerter.info(f"Runner started: mode={s.mode} strategy={s.strategy} symbols={s.symbols}")
    runner.run_forever()


if __name__ == "__main__":
    main()
