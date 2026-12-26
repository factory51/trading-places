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


# What the dashboard shows and what parameters a user may set, with bounds.
STRATEGY_INFO = {
    "buy_and_hold": {
        "label": "Buy and hold",
        "description": "Equal weight in every symbol, always. The baseline to beat.",
        "params": {},
    },
    "ma_trend": {
        "label": "Moving-average trend",
        "description": "Hold a symbol only while its close is above its N-day moving average.",
        "params": {"window": {"label": "Average length (days)", "type": "int", "default": 200, "min": 10, "max": 400}},
    },
    "mean_reversion": {
        "label": "Mean reversion",
        "description": "Buy a symbol that has dropped well below its N-day mean; sell once it is back at the mean.",
        "params": {
            "window": {"label": "Average length (days)", "type": "int", "default": 20, "min": 5, "max": 200},
            "entry_z": {"label": "Entry distance (standard deviations)", "type": "float", "default": 1.5, "min": 0.5, "max": 4.0},
        },
    },
}


def clean_params(name: str, params: dict | None) -> dict:
    """Validated parameters for a strategy, with defaults filled in."""
    if name not in STRATEGY_INFO:
        raise ValueError(f"unknown strategy {name!r}; choose from {sorted(STRATEGY_INFO)}")
    spec = STRATEGY_INFO[name]["params"]
    params = dict(params or {})
    unknown = set(params) - set(spec)
    if unknown:
        raise ValueError(f"unknown parameter(s) for {name}: {', '.join(sorted(unknown))}")
    out = {}
    for key, rule in spec.items():
        value = params.get(key, rule["default"])
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be a number")
        if rule["type"] == "int":
            if int(value) != value:
                raise ValueError(f"{key} must be a whole number")
            value = int(value)
        if not rule["min"] <= value <= rule["max"]:
            raise ValueError(f"{key} must be between {rule['min']} and {rule['max']}")
        out[key] = value
    return out


def make_strategy(name: str, **params) -> Strategy:
    if name not in STRATEGIES:
        raise ValueError(f"unknown strategy {name!r}; choose from {sorted(STRATEGIES)}")
    return STRATEGIES[name](**params)
