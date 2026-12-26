from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

LIVE_ACK = "I-UNDERSTAND-THIS-USES-REAL-MONEY"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    mode: str = "paper"
    allow_live_trading: str = ""
    database_url: str = "sqlite:///./autotrader.db"
    data_dir: str = "./data"

    alpaca_paper_key: str = ""
    alpaca_paper_secret: str = ""
    alpaca_data_feed: str = "iex"

    strategy: str = "ma_trend"
    symbols: str = "SPY,QQQ,IWM,TLT,GLD"
    benchmark: str = "SPY"
    run_after_ny: str = "09:45"
    loop_seconds: int = 30
    closed_loop_seconds: int = 300  # polling interval while the market is closed
    min_trade_value: float = 1.0
    rebalance_band_pct: float = 0.02

    max_position_pct: float = 0.30
    max_gross_exposure_pct: float = 0.95
    max_daily_loss_pct: float = 0.03
    max_drawdown_pct: float = 0.15
    max_orders_per_day: int = 20
    kill_switch: bool = False

    # One-time key that authorises creating the admin account on first run.
    setup_key: str = ""
    # Fernet key that encrypts stored exchange credentials.
    secrets_key: str = ""
    cookie_secure: bool = False  # set to 1 once the site is served over HTTPS
    session_days: int = 14
    invite_days: int = 7
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @property
    def symbol_list(self) -> list[str]:
        return [s.strip().upper() for s in self.symbols.split(",") if s.strip()]

    def check_mode(self) -> None:
        """Refuse anything but paper trading unless every live gate is open."""
        if self.mode == "paper":
            return
        if self.mode != "live":
            raise RuntimeError(f"MODE must be 'paper' or 'live', got {self.mode!r}")
        if self.allow_live_trading != LIVE_ACK:
            raise RuntimeError(
                "MODE=live refused: ALLOW_LIVE_TRADING is not set to the acknowledgement string."
            )
        raise RuntimeError("MODE=live refused: no live broker adapter exists in this version.")


@lru_cache
def get_settings() -> Settings:
    return Settings()
