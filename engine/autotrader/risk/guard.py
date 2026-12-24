from __future__ import annotations

from dataclasses import dataclass, field

from ..core.models import BUY, LIMIT_TOLERANCE as TOLERANCE, SELL, Account, OrderIntent, Position


@dataclass(frozen=True)
class RiskLimits:
    max_position_pct: float = 0.30
    max_gross_exposure_pct: float = 0.95
    max_daily_loss_pct: float = 0.03
    max_drawdown_pct: float = 0.15
    max_orders_per_day: int = 20
    allowlist: frozenset[str] = field(default_factory=frozenset)  # empty = nothing allowed

    @classmethod
    def from_settings(cls, s) -> "RiskLimits":
        return cls(
            s.max_position_pct,
            s.max_gross_exposure_pct,
            s.max_daily_loss_pct,
            s.max_drawdown_pct,
            s.max_orders_per_day,
            frozenset(s.symbol_list),
        )


@dataclass(frozen=True)
class Rejection:
    intent: OrderIntent
    reason: str


class RiskGuard:
    """Every order goes through check_batch before it reaches a broker."""

    def __init__(self, limits: RiskLimits):
        self.limits = limits

    def halt_reason(self, equity: float, day_start_equity: float | None, peak_equity: float | None) -> str | None:
        """A reason to pause trading, or None. Pausing is sticky: the caller
        stores it and only a human clears it."""
        lim = self.limits
        if day_start_equity and day_start_equity > 0:
            loss = 1 - equity / day_start_equity
            if loss >= lim.max_daily_loss_pct:
                return f"daily loss {loss:.2%} reached limit {lim.max_daily_loss_pct:.2%}"
        if peak_equity and peak_equity > 0:
            dd = 1 - equity / peak_equity
            if dd >= lim.max_drawdown_pct:
                return f"drawdown {dd:.2%} reached limit {lim.max_drawdown_pct:.2%}"
        return None

    def check_batch(
        self,
        intents: list[OrderIntent],
        account: Account,
        positions: dict[str, Position],
        prices: dict[str, float],
        orders_today: int = 0,
        paused: bool = False,
    ) -> tuple[list[OrderIntent], list[Rejection]]:
        """Approve or reject each order, projecting holdings forward through
        the batch so sells free up room for later buys."""
        lim = self.limits
        approved: list[OrderIntent] = []
        rejected: list[Rejection] = []
        qty = {s: p.qty for s, p in positions.items()}
        equity = account.equity

        def value(symbol: str) -> float:
            return qty.get(symbol, 0.0) * prices.get(symbol, 0.0)

        for it in intents:
            reason = None
            price = prices.get(it.symbol)
            if paused:
                reason = "trading is paused"
            elif it.symbol not in lim.allowlist:
                reason = f"{it.symbol} is not on the allowlist"
            elif it.side not in (BUY, SELL):
                reason = f"unknown side {it.side!r}"
            elif not (it.qty > 0):
                reason = "quantity must be positive"
            elif not price or price <= 0:
                reason = f"no price for {it.symbol}"
            elif equity <= 0:
                reason = "account equity is not positive"
            elif orders_today + len(approved) >= lim.max_orders_per_day:
                reason = f"daily order limit {lim.max_orders_per_day} reached"
            elif it.side == SELL:
                if it.qty > qty.get(it.symbol, 0.0) + 1e-9:
                    reason = "sell exceeds quantity held (short selling is disabled)"
            else:
                new_value = value(it.symbol) + it.qty * price
                gross = sum(value(s) for s in qty) + it.qty * price
                if new_value > lim.max_position_pct * equity * TOLERANCE:
                    reason = f"position would be {new_value / equity:.1%} of equity, limit {lim.max_position_pct:.1%}"
                elif gross > lim.max_gross_exposure_pct * equity * TOLERANCE:
                    reason = f"total exposure would be {gross / equity:.1%} of equity, limit {lim.max_gross_exposure_pct:.1%}"

            if reason:
                rejected.append(Rejection(it, reason))
                continue
            approved.append(it)
            delta = it.qty if it.side == BUY else -it.qty
            qty[it.symbol] = qty.get(it.symbol, 0.0) + delta
        return approved, rejected
