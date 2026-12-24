"""Textbook example strategies. They exist to exercise the pipeline and to give
a baseline to beat; none of them is a recommendation."""
from __future__ import annotations

from .base import Context, Strategy


class BuyAndHold(Strategy):
    """Equal weight in everything, always. The baseline."""

    name = "buy_and_hold"
    lookback = 1

    def target_weights(self, ctx: Context) -> dict[str, float]:
        n = len(ctx.history)
        return {s: 1.0 / n for s in ctx.history}


class MATrend(Strategy):
    """Hold a symbol only while its close is above its N-day moving average."""

    name = "ma_trend"

    def __init__(self, window: int = 200):
        self.window = window
        self.lookback = window

    def target_weights(self, ctx: Context) -> dict[str, float]:
        n = len(ctx.history)
        out = {}
        for s, df in ctx.history.items():
            close = df["close"].iloc[-self.window :]
            above = len(close) >= self.window and close.iloc[-1] > close.mean()
            out[s] = 1.0 / n if above else 0.0
        return out


class MeanReversion(Strategy):
    """Buy a symbol that has dropped `entry_z` standard deviations below its
    N-day mean; sell once it is back at the mean."""

    name = "mean_reversion"

    def __init__(self, window: int = 20, entry_z: float = 1.5):
        self.window = window
        self.entry_z = entry_z
        self.lookback = window

    def target_weights(self, ctx: Context) -> dict[str, float]:
        n = len(ctx.history)
        out = {}
        for s, df in ctx.history.items():
            close = df["close"].iloc[-self.window :]
            std = close.std()
            if len(close) < self.window or not std > 0:
                out[s] = 0.0
                continue
            z = (close.iloc[-1] - close.mean()) / std
            held = s in ctx.positions and ctx.positions[s].qty > 0
            want = z < 0 if held else z < -self.entry_z
            out[s] = 1.0 / n if want else 0.0
        return out


STRATEGIES = {c.name: c for c in (BuyAndHold, MATrend, MeanReversion)}


def make_strategy(name: str, **params) -> Strategy:
    if name not in STRATEGIES:
        raise ValueError(f"unknown strategy {name!r}; choose from {sorted(STRATEGIES)}")
    return STRATEGIES[name](**params)
