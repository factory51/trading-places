"""Try a strategy on past prices before giving it money.

Uses the same engine as the command-line backtester, the price history of the
connection's own exchange, and that exchange's fee and slippage estimates.
Nothing is stored except a line in the log saying a test was run."""
from __future__ import annotations

import time
from datetime import date, timedelta

import httpx
import requests
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import audit, crypto
from ..backtest.engine import compute_metrics, run_backtest
from ..config import Settings
from ..db import UserRow
from ..risk.guard import RiskLimits
from ..strategies.exits import ExitRules
from ..strategies.library import BuyAndHold, STRATEGY_INFO, clean_params, make_strategy
from .connections import LIMIT_FIELDS, bad, clean_limits, clean_symbols, exit_rules, own_connection
from .deps import client_ip, current_user, get_cfg, get_db, get_exchanges

router = APIRouter()
MAX_YEARS = 10
MAX_POINTS = 400
MIN_DAYS = 60  # fewer tested days than this say nothing


class BacktestIn(BaseModel):
    strategy: str
    params: dict = {}
    symbols: list[str]
    allocation_pct: float = 1.0
    years: float = 5
    exits: dict | None = None
    max_position_pct: float | None = None
    max_gross_exposure_pct: float | None = None
    max_daily_loss_pct: float | None = None
    max_drawdown_pct: float | None = None
    max_orders_per_day: int | None = None


def _shown(m: dict) -> dict:
    return {k: (round(float(v), 6) if v == v else None) for k, v in m.items()}  # NaN has no place in JSON


@router.post("/api/connections/{connection_id}/backtest")
def backtest(connection_id: int, body: BacktestIn, request: Request, db: Session = Depends(get_db),
             user: UserRow = Depends(current_user), cfg: Settings = Depends(get_cfg), exchanges: dict = Depends(get_exchanges)):
    conn = own_connection(db, user, connection_id)
    spec = exchanges.get(conn.exchange)
    if spec is None:
        raise bad("this connection's exchange is no longer available")
    try:
        params = clean_params(body.strategy, body.params)
    except ValueError as e:
        raise bad(str(e))
    symbols = clean_symbols(body.symbols, spec)
    exits = ExitRules.from_dict(exit_rules(body.exits))
    limits = clean_limits(body, cfg)
    if not 0 < body.allocation_pct <= 1:
        raise bad("the share of the budget must be above 0% and at most 100%")
    if not 0.25 <= body.years <= MAX_YEARS:
        raise bad(f"the period must be between 3 months and {MAX_YEARS} years")
    cash = conn.budget * body.allocation_pct
    if cash <= 0:
        raise bad("this connection has no budget to test with")

    strategy = make_strategy(body.strategy, **params)
    end = date.today() - timedelta(days=1)
    first = end - timedelta(days=int(body.years * 365.25))
    warmup = int(strategy.lookback * 1.6) + 15  # days of history the strategy needs before its first decision
    started = time.perf_counter()
    try:
        source = spec.make_bars(crypto.decrypt(cfg.secrets_key, conn.credentials), cfg)
        bars = source.get_daily_bars(sorted(symbols), first - timedelta(days=warmup), end)
    except (requests.ConnectionError, requests.Timeout, httpx.TransportError, ConnectionError, TimeoutError):
        raise bad(f"could not reach {spec.name} for its price history; try again in a moment", 502)
    except Exception as e:  # noqa: BLE001 - an unknown symbol, a refused key and so on
        raise bad(f"{spec.name} did not return price history for those symbols ({type(e).__name__})")
    for s in symbols:
        if s not in bars or len(bars[s]) < strategy.lookback + MIN_DAYS:
            have = len(bars.get(s, []))
            raise bad(f"{s} has {have} days of price history in that period; this strategy needs at least "
                      f"{strategy.lookback + MIN_DAYS}. Choose a longer period or a shorter average.")

    used = {s: bars[s] for s in symbols}
    result = run_backtest(
        strategy, used, start_cash=cash, fee_bps=spec.fee_bps, slippage_bps=spec.slippage_bps,
        limits=RiskLimits(*(limits[f] for f in LIMIT_FIELDS), 10**9, frozenset(symbols)),
        min_trade_value=max(cfg.min_trade_value, spec.min_order_value), band=cfg.rebalance_band_pct, exits=exits)
    # Judge both from the first day the strategy could act, so the wait for history does not count against it.
    import pandas as pd

    start_at = max(result.equity.index[max(0, strategy.lookback - 1)], result.equity.loc[pd.Timestamp(first):].index[0])
    equity = result.equity.loc[start_at:]
    equity = equity * (cash / float(equity.iloc[0]))  # both lines start from the same money on the first tested day
    hold = run_backtest(BuyAndHold(), {s: df.loc[start_at:] for s, df in used.items()}, start_cash=cash,
                        fee_bps=spec.fee_bps, slippage_bps=spec.slippage_bps,
                        min_trade_value=max(cfg.min_trade_value, spec.min_order_value), band=cfg.rebalance_band_pct).equity
    hold = hold.reindex(equity.index).ffill()

    trades = [t for t in result.trades if t["date"] >= start_at.strftime("%Y-%m-%d")]
    invested = float((equity.diff().abs() > 1e-9).mean())  # share of days its value moved at all
    step = max(1, -(-len(equity) // MAX_POINTS))
    keep = sorted(set(range(0, len(equity), step)) | {len(equity) - 1})
    points = [[equity.index[i].strftime("%Y-%m-%d"), round(float(equity.iloc[i]), 2), round(float(hold.iloc[i]), 2)] for i in keep]
    out = {
        "from": equity.index[0].strftime("%Y-%m-%d"), "to": equity.index[-1].strftime("%Y-%m-%d"), "days": int(len(equity)),
        "start_cash": round(cash, 2), "currency": conn.currency,
        "strategy": _shown(compute_metrics(equity)) | {"end_value": round(float(equity.iloc[-1]), 2)},
        "hold": _shown(compute_metrics(hold)) | {"end_value": round(float(hold.iloc[-1]), 2)},
        "trades": len(trades), "exit_sales": result.metrics.get("exits", 0),
        "refused": result.rejections, "days_invested_pct": round(invested, 4),
        "fee_bps": spec.fee_bps, "slippage_bps": spec.slippage_bps,
        "points": points, "last_trades": trades[-8:],
    }
    audit.record(db, "decision", "backtest_run", actor_id=user.id, connection_id=conn.id,
                 subject=STRATEGY_INFO[body.strategy]["label"], ip=client_ip(request), detail={
                     "strategy": body.strategy, "params": params, "symbols": symbols, "exits": body.exits or {},
                     "from": out["from"], "to": out["to"], "seconds": round(time.perf_counter() - started, 2),
                     "total_return": out["strategy"].get("total_return"), "hold_total_return": out["hold"].get("total_return")})
    return out
