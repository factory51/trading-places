from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from ..brokers.simulated import SimulatedBroker
from ..core.rebalance import cap_weights, orders_for_targets
from ..risk.guard import RiskGuard, RiskLimits
from ..strategies.base import Context, Strategy
from ..strategies.exits import ExitRules, apply_exits

TRADING_DAYS = 252


@dataclass
class BacktestResult:
    equity: pd.Series
    benchmark: pd.Series | None
    trades: list[dict]
    fees: float
    rejections: int
    halted: str | None = None
    metrics: dict = field(default_factory=dict)

    def to_report(self) -> dict:
        def curve(s: pd.Series | None):
            if s is None:
                return None
            return [{"date": d.strftime("%Y-%m-%d"), "value": round(float(v), 4)} for d, v in s.items()]

        return {
            "metrics": self.metrics,
            "halted": self.halted,
            "rejections": self.rejections,
            "equity": curve(self.equity),
            "benchmark": curve(self.benchmark),
            "trades": self.trades[-200:],
        }


def stamp(ts) -> str:
    """A bar's time as text: the date alone for daily bars."""
    return ts.strftime("%Y-%m-%d") if ts == ts.normalize() else ts.strftime("%Y-%m-%dT%H:%M")


def compute_metrics(equity: pd.Series) -> dict:
    if len(equity) < 2:
        return {}
    rets = equity.pct_change().dropna()
    years = len(rets) / TRADING_DAYS
    per_year = TRADING_DAYS
    if isinstance(equity.index, pd.DatetimeIndex) and len(equity) > 20:
        # By the calendar, so markets that trade every day are not credited with extra years.
        years = (equity.index[-1] - equity.index[0]).days / 365.25
        per_year = len(rets) / years
    total = equity.iloc[-1] / equity.iloc[0] - 1
    cagr = (1 + total) ** (1 / years) - 1 if years > 0 and total > -1 else float("nan")
    vol = rets.std() * np.sqrt(per_year)
    sharpe = rets.mean() / rets.std() * np.sqrt(per_year) if rets.std() > 0 else 0.0
    max_dd = float((1 - equity / equity.cummax()).max())
    return {
        "total_return": float(total),
        "cagr": float(cagr),
        "volatility": float(vol),
        "sharpe": float(sharpe),
        "max_drawdown": max_dd,
        "days": int(len(equity)),
    }


def run_backtest(
    strategy: Strategy,
    bars: dict[str, pd.DataFrame],
    start_cash: float = 1000.0,
    fee_bps: float = 0.0,
    slippage_bps: float = 5.0,
    limits: RiskLimits | None = None,
    enforce_halts: bool = False,
    min_trade_value: float = 1.0,
    band: float = 0.0,
    benchmark: pd.DataFrame | None = None,
    split: float | None = None,
    exits: ExitRules | None = None,
) -> BacktestResult:
    """Replay daily bars through a strategy.

    The strategy sees bars up to the close of day t and its orders fill at the
    open of day t+1, so it can never trade on a price it could not have known.
    With `limits`, orders go through the same RiskGuard the live runner uses.
    """
    symbols = sorted(bars)
    dates = None
    for s in symbols:
        dates = bars[s].index if dates is None else dates.intersection(bars[s].index)
    if dates is None or len(dates) < 2:
        raise ValueError("not enough overlapping bars to backtest")
    aligned = {s: bars[s].loc[dates] for s in symbols}
    opens = {s: aligned[s]["open"].to_numpy() for s in symbols}
    closes = {s: aligned[s]["close"].to_numpy() for s in symbols}

    broker = SimulatedBroker(start_cash, fee_bps=fee_bps, slippage_bps=slippage_bps)
    guard = RiskGuard(limits) if limits else None
    pending: list = []
    equity_curve: list[float] = []
    trades: list[dict] = []
    rejections = 0
    halted: str | None = None
    peak = start_cash
    opened: dict = {}  # symbol -> day its current holding was first bought
    exit_state: dict = {}
    exit_count = 0

    for i, day in enumerate(dates):
        # 1. Open: fill what was decided after yesterday's close.
        broker.set_prices({s: opens[s][i] for s in symbols})
        for intent in pending:
            order = broker.submit_order(intent)
            if order.status == "filled":
                trades.append(
                    {
                        "date": stamp(day),
                        "symbol": order.symbol,
                        "side": order.side,
                        "qty": round(order.filled_qty, 6),
                        "price": round(float(order.filled_avg_price), 4),
                    }
                )
        pending = []

        # 2. Close: mark to market.
        close_prices = {s: closes[s][i] for s in symbols}
        broker.set_prices(close_prices)
        account = broker.get_account()
        prev_equity = equity_curve[-1] if equity_curve else start_cash
        equity_curve.append(account.equity)
        peak = max(peak, account.equity)

        if guard and enforce_halts and not halted:
            reason = guard.halt_reason(account.equity, prev_equity, peak)
            if reason:
                halted = f"{day.strftime('%Y-%m-%d')}: {reason}"

        # 3. Decide tomorrow's orders from completed bars only.
        if i + 1 < strategy.lookback or i == len(dates) - 1:
            continue
        positions = broker.get_positions()
        history = {s: aligned[s].iloc[: i + 1] for s in symbols}
        weights = strategy.target_weights(Context(history, positions))
        if exits and exits.active:
            opened = {s: opened.get(s, day.date()) for s in positions}
            priced = {s: float(p) for s, p in close_prices.items()}
            # Decided after this close, acted on at the next open: the same one-day lag the runner has.
            weights, _, exit_state, hit = apply_exits(exits, weights, {}, positions, priced, opened,
                                                      dates[i + 1].date(), exit_state)
            exit_count += len(hit)
        if limits:
            weights = cap_weights(weights, limits.max_position_pct, limits.max_gross_exposure_pct)
        intents = orders_for_targets(weights, account.equity, positions, close_prices, min_trade_value, band,
                                     limits.max_gross_exposure_pct if limits else None)
        if guard:
            intents, rej = guard.check_batch(intents, account, positions, close_prices, paused=bool(halted))
            rejections += len(rej)
        pending = intents

    equity = pd.Series(equity_curve, index=dates, name="equity")
    bench = None
    if benchmark is not None:
        b = benchmark["close"].reindex(dates).ffill().bfill()
        bench = (b / b.iloc[0] * start_cash).rename("benchmark")

    metrics = {"strategy": compute_metrics(equity), "trades": len(trades), "fees": round(broker.fees_paid, 4)}
    if exits and exits.active:
        metrics["exits"] = exit_count
    if bench is not None:
        metrics["benchmark"] = compute_metrics(bench)
    if split and 0 < split < 1:
        cut = int(len(equity) * split)
        metrics["in_sample"] = compute_metrics(equity.iloc[:cut])
        metrics["out_of_sample"] = compute_metrics(equity.iloc[cut:])
        metrics["split_date"] = dates[cut].strftime("%Y-%m-%d")
    return BacktestResult(equity, bench, trades, broker.fees_paid, rejections, halted, metrics)
