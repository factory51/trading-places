"""Exit rules that sit on top of any strategy: sell a holding once it has made
enough, lost too much, or been held too long, and optionally stay out of it
for a while afterwards.

Checked once per bar against the latest completed close, like everything else,
so a target is acted on the day after the price passes it, not the moment it
does. The function is pure; the runner and the backtester both call it."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from ..core.models import Position
from .base import px

EXIT_INFO = {
    "take_profit_pct": {
        "label": "Profit target (%)", "type": "pct", "min": 0.001, "max": 5.0,
        "help": "Sell a holding once its latest close is this far above what it cost. Empty means no target: only the "
                "strategy's own rule sells. A small target is reached often but leaves little after fees and caps every win.",
    },
    "stop_loss_pct": {
        "label": "Stop-loss (%)", "type": "pct", "min": 0.001, "max": 0.9,
        "help": "Sell a holding once its latest close is this far below what it cost. Empty means no stop. It is checked "
                "once a day, so after a sharp fall the sale can be at a worse price than the stop.",
    },
    "max_hold_days": {
        "label": "Longest holding (days)", "type": "int", "min": 1, "max": 3650,
        "help": "Sell a holding after this many calendar days whatever it has done. Empty means no limit.",
    },
    "rebuy_wait_days": {
        "label": "Wait before buying again (days)", "type": "int", "min": 0, "max": 365,
        "help": "After one of these rules sells a symbol, leave it alone for this many days. At 0 the strategy may buy it "
                "back at its next daily check if its own rule still wants it, which for an always-invested strategy means "
                "selling and rebuying for nothing but the fees.",
    },
}


@dataclass(frozen=True)
class ExitRules:
    take_profit_pct: float | None = None
    stop_loss_pct: float | None = None
    max_hold_days: int | None = None
    rebuy_wait_days: int = 0

    @property
    def active(self) -> bool:
        return bool(self.take_profit_pct or self.stop_loss_pct or self.max_hold_days)

    @classmethod
    def from_dict(cls, raw: dict | None) -> "ExitRules":
        raw = raw or {}
        return cls(raw.get("take_profit_pct"), raw.get("stop_loss_pct"), raw.get("max_hold_days"), int(raw.get("rebuy_wait_days") or 0))


def clean_exits(raw: dict | None) -> dict:
    """Validate what a user sent. Empty or missing values switch a rule off."""
    raw = raw or {}
    unknown = set(raw) - set(EXIT_INFO)
    if unknown:
        raise ValueError(f"unknown exit setting: {sorted(unknown)[0]}")
    out: dict = {}
    for key, rule in EXIT_INFO.items():
        value = raw.get(key)
        if value is None or value == "":
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{rule['label']} must be a number")
        if rule["type"] == "int":
            if value != int(value):
                raise ValueError(f"{rule['label']} must be a whole number")
            value = int(value)
        if value == 0 and key != "rebuy_wait_days":
            continue
        if not rule["min"] <= value <= rule["max"]:
            shown = (lambda v: f"{v * 100:g}%") if rule["type"] == "pct" else str
            raise ValueError(f"{rule['label']} must be between {shown(rule['min'])} and {shown(rule['max'])}")
        out[key] = value
    if not ExitRules.from_dict(out).active:
        return {}  # a wait on its own does nothing
    return out


def apply_exits(rules: ExitRules, weights: dict[str, float], reasons: dict[str, str], positions: dict[str, Position],
                prices: dict[str, float], held_since: dict[str, date], today: date,
                state: dict[str, dict]) -> tuple[dict[str, float], dict[str, str], dict[str, dict], list[dict]]:
    """Overrule the strategy's wanted weights where an exit rule says sell.

    `state` remembers which symbols were sold by a rule and when, so they can
    be kept out for the waiting time. Returns new weights, reasons and state,
    plus the exits triggered on this call."""
    weights, reasons, state = dict(weights), dict(reasons), {s: dict(v) for s, v in (state or {}).items()}
    triggered: list[dict] = []
    if not rules.active:
        return weights, reasons, {}, triggered

    for symbol in sorted(set(weights) | set(positions)):
        pos = positions.get(symbol)
        held = bool(pos and pos.qty > 0)
        past = state.get(symbol)
        if past:
            sold_on = date.fromisoformat(past["date"])
            free_on = sold_on + timedelta(days=rules.rebuy_wait_days)
            if today < free_on or (held and today <= sold_on):
                weights[symbol] = 0.0
                reasons[symbol] = (f"Sold on {sold_on} ({past['why']}). It is not bought again before {free_on}."
                                   if not held else f"Being sold ({past['why']}).")
                continue
            state.pop(symbol)
        if not held:
            continue

        price = prices.get(symbol)
        gain = price / pos.avg_price - 1 if price and pos.avg_price else 0.0
        days = max(0, (today - held_since[symbol]).days) if symbol in held_since else 0
        moved = f"Last close {px(price)} is {abs(gain) * 100:.1f}% {'above' if gain >= 0 else 'below'} its cost of {px(pos.avg_price)}"
        why = sentence = None
        if rules.stop_loss_pct and gain <= -rules.stop_loss_pct:
            why = f"stop-loss of {rules.stop_loss_pct * 100:g}%"
            sentence = f"{moved}, past the stop-loss of {rules.stop_loss_pct * 100:g}%, so it is sold."
        elif rules.take_profit_pct and gain >= rules.take_profit_pct:
            why = f"profit target of {rules.take_profit_pct * 100:g}%"
            sentence = f"{moved}, past the profit target of {rules.take_profit_pct * 100:g}%, so it is sold."
        elif rules.max_hold_days and days >= rules.max_hold_days:
            why = f"held {days} days"
            sentence = f"Held for {days} days, the longest allowed is {rules.max_hold_days}, so it is sold. {moved}."
        if why:
            weights[symbol] = 0.0
            reasons[symbol] = sentence
            state[symbol] = {"date": today.isoformat(), "why": why}
            triggered.append({"symbol": symbol, "why": why, "gain_pct": round(gain * 100, 2), "days_held": days})
        elif weights.get(symbol, 0.0) > 0:
            limits = [f"profit target {rules.take_profit_pct * 100:g}%" if rules.take_profit_pct else "",
                      f"stop-loss {rules.stop_loss_pct * 100:g}%" if rules.stop_loss_pct else "",
                      f"day {days} of at most {rules.max_hold_days}" if rules.max_hold_days else ""]
            reasons[symbol] = f"{reasons.get(symbol, '')} {moved} ({', '.join(x for x in limits if x)}).".strip()
    return weights, reasons, state, triggered
