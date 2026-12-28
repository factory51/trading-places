from __future__ import annotations

from ..config import get_settings
from .registry import CredentialField, ExchangeSpec, register
from .schedule import AlwaysOpenSchedule, SessionSchedule


def _broker(creds: dict):
    from ..brokers.alpaca_paper import AlpacaPaperBroker

    return AlpacaPaperBroker(creds.get("key", ""), creds.get("secret", ""))


def _bars(creds: dict, settings):
    from ..brokers.alpaca_paper import AlpacaBars

    return AlpacaBars(creds.get("key", ""), creds.get("secret", ""), getattr(settings, "alpaca_data_feed", "iex"))


ALPACA_PAPER = register(ExchangeSpec(
    id="alpaca_paper",
    name="Alpaca (paper trading)",
    currency="USD",
    asset_class="stocks",
    schedule=SessionSchedule("America/New_York", get_settings().run_after_ny),
    credential_fields=(CredentialField("key", "API key ID", secret=False), CredentialField("secret", "API secret")),
    account_field="key",
    make_broker=_broker,
    make_bars=_bars,
    benchmark="SPY",
    default_symbols=("SPY", "QQQ", "IWM", "TLT", "GLD"),
    account_group="alpaca_paper",
    symbol_pattern=r"[A-Z][A-Z0-9.]{0,9}",
    symbol_hint="US stock and ETF tickers, for example SPY, QQQ",
    setup_steps=(
        "Create a free account at https://alpaca.markets and sign in to the dashboard.",
        "Use the account switcher in the top-left corner to select your Paper account.",
        "In the API Keys panel on the home page, choose Generate New Keys.",
        "Copy the key ID (it starts with PK) and the secret, which is shown only once, into the form below.",
    ),
))


def _crypto_broker(creds: dict):
    from ..brokers.alpaca_crypto import AlpacaCryptoPaperBroker

    return AlpacaCryptoPaperBroker(creds.get("key", ""), creds.get("secret", ""))


def _crypto_bars(creds: dict, settings):
    from ..brokers.alpaca_crypto import AlpacaCryptoBars

    return AlpacaCryptoBars(creds.get("key", ""), creds.get("secret", ""))


ALPACA_CRYPTO_PAPER = register(ExchangeSpec(
    id="alpaca_crypto_paper",
    name="Alpaca crypto (paper trading)",
    currency="USD",
    asset_class="crypto",
    # Daily bars close at midnight UTC; trade once the finished bar is published.
    schedule=AlwaysOpenSchedule("00:15"),
    credential_fields=ALPACA_PAPER.credential_fields,
    account_field="key",
    make_broker=_crypto_broker,
    make_bars=_crypto_bars,
    benchmark="BTC/USD",
    default_symbols=("BTC/USD", "ETH/USD"),
    fee_bps=25.0,
    account_group="alpaca_paper",
    symbol_pattern=r"[A-Z0-9]{2,10}/USD",
    symbol_hint="Pairs priced in US dollars, for example BTC/USD, ETH/USD",
    min_order_value=2.0,
    fee_tolerance=0.01, timeframes=("1d", "1h"),
    setup_steps=(
        "This is the crypto side of an Alpaca paper account. It trades around the clock, once a day just after midnight UTC.",
        "It uses the same paper API key and secret as Alpaca stocks: if you already connected that, enter the same pair again here.",
        "Both connections draw on the one account's cash, so their budgets together cannot be more than the account holds.",
    ),
))
