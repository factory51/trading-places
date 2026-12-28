"""Textbook example strategies. They exist to exercise the pipeline and to give
a baseline to beat; none of them is a recommendation."""
from __future__ import annotations

import numpy as np

from .base import Context, Strategy, px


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
            close = df["close"].to_numpy()[-self.window :]  # plain arrays: this runs once per bar per symbol in a backtest
            above = len(close) >= self.window and close[-1] > close.mean()
            out[s] = 1.0 / n if above else 0.0
        return out

    def explain(self, ctx: Context) -> dict[str, str]:
        out = {}
        for s, df in ctx.history.items():
            close = df["close"].iloc[-self.window :]
            last, mean = float(close.iloc[-1]), float(close.mean())
            gap = (last / mean - 1) * 100
            if last > mean:
                out[s] = f"Last close {px(last)} is {gap:.1f}% above its {self.window}-{self.unit} average of {px(mean)}, so it is held."
            else:
                out[s] = f"Last close {px(last)} is {abs(gap):.1f}% below its {self.window}-{self.unit} average of {px(mean)}, so it is not held."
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
            close = df["close"].to_numpy()[-self.window :]
            std = close.std(ddof=1) if len(close) > 1 else 0.0
            if len(close) < self.window or not std > 0:
                out[s] = 0.0
                continue
            z = (close[-1] - close.mean()) / std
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
            where = f"Last close {px(last)} is {abs(z):.1f} standard deviations {'below' if z < 0 else 'above'} its {self.window}-{self.unit} average of {px(mean)}"
            held = s in ctx.positions and ctx.positions[s].qty > 0
            if held:
                out[s] = f"{where}. Already held: " + ("kept until the price is back at the average." if z < 0 else "back at the average, so it is sold.")
            elif z < -self.entry_z:
                out[s] = f"{where}, past the entry distance of {self.entry_z:g}, so it is bought."
            else:
                out[s] = f"{where}. It is bought only once it is more than {self.entry_z:g} below, so it is not held."
        return out


def rsi(close, length: int) -> float:
    """Wilder's relative strength index of the latest close: 0 after nothing
    but falls, 100 after nothing but rises."""
    values = np.asarray(close, dtype=float)[-(20 * length + 1):]  # older bars no longer weigh anything
    change = np.diff(values)
    if change.size == 0:
        return 50.0
    keep = 1 - 1 / length
    weights = keep ** np.arange(change.size - 1, -1, -1) / length
    weights[0] = keep ** (change.size - 1)  # the first change seeds the average
    gain = float(np.dot(weights, np.clip(change, 0, None)))
    loss = float(np.dot(weights, np.clip(-change, 0, None)))
    if loss == 0:
        return 100.0 if gain > 0 else 50.0
    return 100 - 100 / (1 + gain / loss)


class RSIPullback(Strategy):
    """Buy a short, sharp dip in a symbol that is in a long-term uptrend; sell
    as soon as it closes back above its short average."""

    name = "rsi_pullback"

    def __init__(self, rsi_length: int = 2, entry_rsi: float = 10.0, trend_window: int = 200, exit_window: int = 5):
        self.rsi_length, self.entry_rsi = rsi_length, entry_rsi
        self.trend_window, self.exit_window = trend_window, exit_window
        self.lookback = max(trend_window, exit_window, rsi_length + 1)

    def _read(self, ctx: Context, symbol: str):
        close = ctx.history[symbol]["close"].to_numpy()
        if len(close) < self.lookback:
            return None
        last = float(close[-1])
        held = symbol in ctx.positions and ctx.positions[symbol].qty > 0
        return (last, float(close[-self.trend_window:].mean()), float(close[-self.exit_window:].mean()),
                rsi(close, self.rsi_length), held)

    def target_weights(self, ctx: Context) -> dict[str, float]:
        n = len(ctx.history)
        out = {}
        for s in ctx.history:
            read = self._read(ctx, s)
            if read is None:
                out[s] = 0.0
                continue
            last, trend, short, strength, held = read
            want = last <= short if held else (last > trend and strength < self.entry_rsi)
            out[s] = 1.0 / n if want else 0.0
        return out

    def explain(self, ctx: Context) -> dict[str, str]:
        out = {}
        for s in ctx.history:
            read = self._read(ctx, s)
            if read is None:
                out[s] = "Not enough price history yet, so it is not held."
                continue
            last, trend, short, strength, held = read
            if held:
                out[s] = (f"Already held. Last close {px(last)} is above its {self.exit_window}-{self.unit} average of {px(short)}: the bounce has come, so it is sold."
                          if last > short else
                          f"Already held. Last close {px(last)} is still at or below its {self.exit_window}-{self.unit} average of {px(short)}, so it is kept until it closes above it.")
            elif last <= trend:
                out[s] = f"Last close {px(last)} is below its {self.trend_window}-{self.unit} average of {px(trend)}: not in an uptrend, so dips are not bought."
            elif strength < self.entry_rsi:
                out[s] = (f"In an uptrend (close {px(last)} above its {self.trend_window}-{self.unit} average of {px(trend)}) and the "
                          f"{self.rsi_length}-{self.unit} RSI is {strength:.0f}, under {self.entry_rsi:g}: a sharp dip, so it is bought.")
            else:
                out[s] = (f"In an uptrend, but the {self.rsi_length}-{self.unit} RSI is {strength:.0f}. It is bought only on a sharp dip, "
                          f"when that drops under {self.entry_rsi:g}, so it is not held.")
        return out


STRATEGIES = {c.name: c for c in (BuyAndHold, MATrend, MeanReversion, RSIPullback)}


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
    "rsi_pullback": {
        "label": "RSI pullback",
        "description": "Buy a sharp dip in a symbol that is in an uptrend; sell on the first bounce.",
        "how": [
            "It only looks at symbols trading above their long-term average, meaning in an uptrend. In those it waits for a short, "
            "sharp dip, measured by the RSI: a 0 to 100 score of how much of the recent movement was down (low) or up (high). "
            "When the score drops under the entry level it buys.",
            "It sells as soon as the price closes back above its short average, which is usually within a few days, and then "
            "waits in cash for the next dip. Most of the time it holds nothing.",
            "The idea is that brief sell-offs inside a rising market tend to recover quickly. Trades are short and wins are "
            "small and frequent; the risk is the dip that keeps falling, which it holds all the way down until the price "
            "manages a close above the short average. A stop-loss (under Taking profit and cutting losses) limits that.",
        ],
        "params": {
            "rsi_length": {
                "label": "RSI length (days)", "type": "int", "default": 2, "min": 2, "max": 30,
                "help": "How many days the dip is measured over. 2 is the usual choice for this strategy: it reacts to a "
                        "couple of bad days in a row. Longer lengths signal less often.",
            },
            "entry_rsi": {
                "label": "Buy when RSI is under", "type": "float", "default": 10.0, "min": 1.0, "max": 50.0,
                "help": "How sharp the dip must be. 10 is the usual level. Lower (say 5) waits for harder falls and trades "
                        "less; higher (say 25) buys milder dips more often.",
            },
            "trend_window": {
                "label": "Uptrend average (days)", "type": "int", "default": 200, "min": 20, "max": 400,
                "help": "A symbol counts as in an uptrend while it closes above its average over this many days. This only "
                        "filters what may be bought; it does not make trades slow. 200 is the common convention.",
            },
            "exit_window": {
                "label": "Sell above average of (days)", "type": "int", "default": 5, "min": 2, "max": 50,
                "help": "It sells on the first close above the average of this many days. 5 takes the first bounce; longer "
                        "holds on for more of the recovery and stays in longer when there is none.",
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


def make_strategy(name: str, timeframe: str = "1d", **params) -> Strategy:
    if name not in STRATEGIES:
        raise ValueError(f"unknown strategy {name!r}; choose from {sorted(STRATEGIES)}")
    strategy = STRATEGIES[name](**params)
    strategy.unit = "hour" if timeframe == "1h" else "day"  # the same rules, counted in hourly bars
    return strategy
