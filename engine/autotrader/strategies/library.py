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

    def explain(self, ctx: Context) -> dict[str, str]:
        return {s: "Always held, at an equal share with the other symbols." for s in ctx.history}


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

    def explain(self, ctx: Context) -> dict[str, str]:
        out = {}
        for s, df in ctx.history.items():
            close = df["close"].iloc[-self.window :]
            last, mean = float(close.iloc[-1]), float(close.mean())
            gap = (last / mean - 1) * 100
            if last > mean:
                out[s] = f"Last close {last:,.2f} is {gap:.1f}% above its {self.window}-day average of {mean:,.2f}, so it is held."
            else:
                out[s] = f"Last close {last:,.2f} is {abs(gap):.1f}% below its {self.window}-day average of {mean:,.2f}, so it is not held."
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

    def explain(self, ctx: Context) -> dict[str, str]:
        out = {}
        for s, df in ctx.history.items():
            close = df["close"].iloc[-self.window :]
            std = close.std()
            if len(close) < self.window or not std > 0:
                out[s] = "Not enough price movement to judge, so it is not held."
                continue
            last, mean = float(close.iloc[-1]), float(close.mean())
            z = (last - mean) / float(std)
            where = f"Last close {last:,.2f} is {abs(z):.1f} standard deviations {'below' if z < 0 else 'above'} its {self.window}-day average of {mean:,.2f}"
            held = s in ctx.positions and ctx.positions[s].qty > 0
            if held:
                out[s] = f"{where}. Already held: " + ("kept until the price is back at the average." if z < 0 else "back at the average, so it is sold.")
            elif z < -self.entry_z:
                out[s] = f"{where}, past the entry distance of {self.entry_z:g}, so it is bought."
            else:
                out[s] = f"{where}. It is bought only once it is more than {self.entry_z:g} below, so it is not held."
        return out


STRATEGIES = {c.name: c for c in (BuyAndHold, MATrend, MeanReversion)}


# What the dashboard shows and what parameters a user may set, with bounds.
SHARED_NOTES = [
    "It looks once a day at completed daily prices, never at today's unfinished day, and trades at most once a day.",
    "Every symbol that qualifies gets an equal part of this strategy's money: with 5 symbols, up to 20% each. "
    "A symbol that does not qualify gets nothing, and its part stays in cash. The risk limits can cut a part down further.",
    "These are textbook rules, included as working examples. Nothing here is a recommendation, and the starting "
    "settings are conventions, not tuned values.",
]

STRATEGY_INFO = {
    "buy_and_hold": {
        "label": "Buy and hold",
        "description": "Equal weight in every symbol, always. The baseline to beat.",
        "how": [
            "Holds every symbol on its list all the time, each at an equal share, and only trades to bring the shares back "
            "into line when prices have pulled them apart.",
            "It makes no judgement about the market. It is here as the yardstick: a cleverer strategy that cannot beat simply "
            "holding the same symbols is not earning its keep.",
        ],
        "params": {},
    },
    "ma_trend": {
        "label": "Moving-average trend",
        "description": "Hold a symbol only while its close is above its N-day moving average.",
        "how": [
            "For each symbol it compares the latest closing price with the average close over the last N days. Above the "
            "average, the symbol is held; below it, the symbol is sold and its share waits in cash.",
            "The idea is to be in a market while it is rising and out during long falls. The cost is that it always acts late: "
            "it buys after a rise has started and sells after a fall has started, and in a sideways market it can be "
            "whipped in and out at a small loss each time.",
        ],
        "params": {"window": {
            "label": "Average length (days)", "type": "int", "default": 200, "min": 10, "max": 400,
            "help": "How many days the average covers. 200 trading days is about ten months and is simply the most widely "
                    "used convention for a long-term trend. Shorter (say 50) reacts faster and trades more often, with more "
                    "false signals; longer reacts slower and trades rarely.",
        }},
    },
    "mean_reversion": {
        "label": "Mean reversion",
        "description": "Buy a symbol that has dropped well below its N-day mean; sell once it is back at the mean.",
        "how": [
            "For each symbol it measures how far the latest close is from the average of the last N days, counted in "
            "standard deviations (the symbol's own typical day-to-day spread). When the price has dropped unusually far "
            "below the average it buys, and it sells once the price is back up at the average.",
            "The idea is that sharp drops often bounce. The risk is the opposite of the trend strategy's: it buys what is "
            "falling, so when a drop turns out to be the start of a long decline it holds a loser until the loss limits step in.",
        ],
        "params": {
            "window": {
                "label": "Average length (days)", "type": "int", "default": 20, "min": 5, "max": 200,
                "help": "How many days the average and the typical spread are measured over. 20 trading days is about a "
                        "month. Shorter makes it react to smaller, briefer dips.",
            },
            "entry_z": {
                "label": "Entry distance (standard deviations)", "type": "float", "default": 1.5, "min": 0.5, "max": 4.0,
                "help": "How unusual a drop must be before it buys. At 1.5 it buys on a drop seen roughly one day in "
                        "fifteen; higher waits for rarer, deeper drops and trades less; lower buys smaller dips more often.",
            },
        },
    },
}
for _info in STRATEGY_INFO.values():
    _info["notes"] = SHARED_NOTES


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
