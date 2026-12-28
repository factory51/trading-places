from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

import pandas as pd

from ..core.models import Position


def px(value: float) -> str:
    """A price as text: two decimals, or four significant figures for prices under 1."""
    return f"{value:,.2f}" if abs(value) >= 1 else f"{value:.4g}"


@dataclass(frozen=True)
class Context:
    """What a strategy may look at: completed daily bars up to and including
    the latest close, and what the account currently holds."""

    history: dict[str, pd.DataFrame]
    positions: dict[str, Position]


class Strategy(ABC):
    name: str = "base"
    #: number of completed bars needed before the strategy has an opinion
    lookback: int = 1
    #: what one bar is, for the explanations: "day", or "hour" when traded hourly
    unit: str = "day"

    def explain(self, ctx: Context) -> dict[str, str]:
        """One plain sentence per symbol saying why it is, or is not, wanted
        right now. Shown to the user and written to the log with each decision."""
        return {}

    @abstractmethod
    def target_weights(self, ctx: Context) -> dict[str, float]:
        """Target fraction of equity per symbol (long only, 0..1).

        Return a weight for every symbol the strategy manages; 0 means "hold
        none". Called after a session closes; orders fill at the next open.
        """
