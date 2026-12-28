"""The exchanges this install can trade on.

To add one: write a Broker and a BarSource for it, describe it with an
ExchangeSpec, and call register(). Nothing else in the engine, API or
dashboard needs to know about it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..core.broker import BarSource, Broker
from .schedule import Schedule


@dataclass(frozen=True)
class CredentialField:
    name: str
    label: str
    secret: bool = True


@dataclass(frozen=True)
class ExchangeSpec:
    id: str
    name: str
    currency: str
    asset_class: str  # "stocks" | "crypto"
    schedule: Schedule
    credential_fields: tuple[CredentialField, ...]
    #: the credential that identifies the account (shown as a hint, used to spot duplicates)
    account_field: str
    make_broker: Callable[[dict], Broker]
    make_bars: Callable[[dict, object], BarSource]  # (credentials, settings)
    benchmark: str
    default_symbols: tuple[str, ...]
    fee_bps: float = 0.0  # estimated fee on sells, taken from the cash received
    slippage_bps: float = 5.0
    paper: bool = True
    setup_steps: tuple[str, ...] = ()
    #: exchanges that are views of one underlying account (same keys, same cash) share a group
    account_group: str = ""
    symbol_pattern: str = ""  # regular expression a tradable symbol must match
    symbol_hint: str = ""
    min_order_value: float = 0.0
    #: largest part of a holding the exchange may take as its fee (crypto fees
    #: come out of the coins bought); a bigger gap is a real mismatch
    fee_tolerance: float = 0.0
    #: how often a strategy may trade here: "1d" once a day, "1h" every hour
    timeframes: tuple[str, ...] = ("1d",)

    def public(self) -> dict:
        return {
            "id": self.id, "name": self.name, "currency": self.currency, "asset_class": self.asset_class,
            "paper": self.paper, "benchmark": self.benchmark, "default_symbols": list(self.default_symbols),
            "fields": [{"name": f.name, "label": f.label, "secret": f.secret} for f in self.credential_fields],
            "setup_steps": list(self.setup_steps), "symbol_hint": self.symbol_hint, "timeframes": list(self.timeframes),
            "always_open": type(self.schedule).__name__ == "AlwaysOpenSchedule",
        }


EXCHANGES: dict[str, ExchangeSpec] = {}


def register(spec: ExchangeSpec) -> ExchangeSpec:
    if not spec.paper:
        raise ValueError("only paper-trading exchanges can be registered in this version")
    EXCHANGES[spec.id] = spec
    return spec


def load_builtin() -> dict[str, ExchangeSpec]:
    """Import the bundled adapters (each registers itself)."""
    from . import alpaca  # noqa: F401  (stocks and crypto)

    return EXCHANGES
