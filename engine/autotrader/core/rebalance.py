from __future__ import annotations

import math

from .models import BUY, LIMIT_TOLERANCE, SELL, OrderIntent, Position

QTY_DECIMALS = 6


def cap_weights(weights: dict[str, float], max_position: float, max_gross: float) -> dict[str, float]:
    """Clamp long-only target weights to the per-position and total limits."""
    capped = {s: min(max(w, 0.0), max_position) for s, w in weights.items()}
    gross = sum(capped.values())
    if gross > max_gross > 0:
        scale = max_gross / gross
        capped = {s: w * scale for s, w in capped.items()}
    return capped


def orders_for_targets(
    weights: dict[str, float],
    equity: float,
    positions: dict[str, Position],
    prices: dict[str, float],
    min_trade_value: float = 1.0,
    band: float = 0.0,
    max_gross: float | None = None,
) -> list[OrderIntent]:
    """Orders that move current holdings to the target weights. Sells come first.

    Only symbols named in `weights` are touched, so anything else held in the
    account is left alone. An existing position is only resized when it has
    drifted from its target by more than `band` (a fraction of equity), which
    stops the account trading a few cents every day. If skipping those small
    trims would leave the account above `max_gross` (fraction of equity), the
    band is dropped for this pass so the trims make room for the buys.
    """
    sells: list[OrderIntent] = []
    buys: list[OrderIntent] = []
    for symbol in sorted(weights):
        price = prices.get(symbol)
        if not price or price <= 0 or math.isnan(price):
            continue
        held = positions[symbol].qty if symbol in positions else 0.0
        target_value = weights[symbol] * equity
        diff = target_value - held * price
        if weights[symbol] <= 0 and held > 0:
            sells.append(OrderIntent(symbol, SELL, held))  # exit completely, no dust
            continue
        threshold = max(min_trade_value, band * equity) if held > 0 else min_trade_value
        if abs(diff) < threshold:
            continue
        qty = math.floor(abs(diff) / price * 10**QTY_DECIMALS) / 10**QTY_DECIMALS
        if qty <= 0:
            continue
        if diff > 0:
            buys.append(OrderIntent(symbol, BUY, qty))
        else:
            sells.append(OrderIntent(symbol, SELL, min(qty, held)))
    if band > 0 and max_gross is not None and buys:
        after = sum(positions[s].qty * prices[s] for s in weights if s in positions and prices.get(s))
        after += sum(i.qty * prices[i.symbol] * (1 if i.side == BUY else -1) for i in sells + buys)
        if after > max_gross * equity * LIMIT_TOLERANCE:
            return orders_for_targets(weights, equity, positions, prices, min_trade_value, 0.0)
    return sells + buys
