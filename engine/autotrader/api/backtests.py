"""Try a strategy on past prices before giving it money.

Uses the same engine as the command-line backtester, the price history of the
connection's own exchange, and that exchange's fee and slippage estimates.
Nothing is stored except a line in the log saying a test was run."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import pandas as pd

import httpx
import requests
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import audit, crypto
from ..backtest.engine import compute_metrics, run_backtest, stamp
from ..config import Settings
from ..db import UserRow
from ..risk.guard import RiskLimits
from ..strategies.exits import ExitRules
from ..strategies.library import BuyAndHold, STRATEGY_INFO, clean_params, make_strategy
from .connections import LIMIT_FIELDS, bad, clean_limits, clean_symbols, clean_timeframe, exit_rules, own_connection
from .deps import client_ip, current_user, get_cfg, get_db, get_exchanges

router = APIRouter()
MAX_YEARS = 10
MAX_HOURLY_YEARS = 1  # 8,760 bars a symbol
MAX_POINTS = 400
MIN_DAYS = 60  # fewer tested days than this say nothing


class BacktestIn(BaseModel):
    strategy: str
    params: dict = {}
    symbols: list[str]
    allocation_pct: float = 1.0
    years: float = 5
    exits: dict | None = None
    timeframe: str | None = None
    max_position_pct: float | None = None
    max_gross_exposure_pct: float | None = None
    max_daily_loss_pct: float | None = None
    max_drawdown_pct: float | None = None
    max_orders_per_day: int | None = None


# Hourly history is large and slow to download, and people re-run a test many
# times while adjusting settings, so recent downloads are kept for a while.
# Prices are public market data, the same for every user of an exchange.
_CACHE: dict[tuple[str, str], tuple[float, datetime, datetime, pd.DataFrame]] = {}
_CACHE_SECONDS = 45 * 60
_CACHE_SYMBOLS = 40
_cache_lock = threading.Lock()


def _hourly(exchange: str, source, symbols: list[str], since: datetime, now: datetime) -> dict[str, pd.DataFrame]:
    def one(symbol: str) -> pd.DataFrame:
        with _cache_lock:
            hit = _CACHE.get((exchange, symbol))
        if hit and time.monotonic() - hit[0] < _CACHE_SECONDS and hit[1] <= since and hit[2] == now:
            return hit[3]
        df = source.get_bars([symbol], since, now, "1h")[symbol]
        with _cache_lock:
            if len(_CACHE) >= _CACHE_SYMBOLS:
                _CACHE.pop(min(_CACHE, key=lambda k: _CACHE[k][0]))
            _CACHE[(exchange, symbol)] = (time.monotonic(), since, now, df)
        return df

    with ThreadPoolExecutor(max_workers=min(6, len(symbols))) as pool:  # one download per symbol, side by side
        frames = list(pool.map(one, symbols))
    return {s: df[df.index >= pd.Timestamp(since)] for s, df in zip(symbols, frames)}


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
    timeframe = clean_timeframe(body.timeframe, spec)
    hourly = timeframe == "1h"
    limits = clean_limits(body, cfg, timeframe=timeframe)
    if not 0 < body.allocation_pct <= 1:
        raise bad("the share of the budget must be above 0% and at most 100%")
    if hourly and not 1 / 13 <= body.years <= MAX_HOURLY_YEARS:
        raise bad("an hourly test can cover between 1 month and 1 year")
    if not hourly and not 0.25 <= body.years <= MAX_YEARS:
        raise bad(f"the period must be between 3 months and {MAX_YEARS} years")
    cash = conn.budget * body.allocation_pct
    if cash <= 0:
        raise bad("this connection has no budget to test with")

    strategy = make_strategy(body.strategy, timeframe, **params)
    end = date.today() - timedelta(days=1)
    first = end - timedelta(days=int(body.years * 365.25))
    warmup = int(strategy.lookback * 1.6) + 15  # days of history the strategy needs before its first decision
    if hourly:
        warmup = int(strategy.lookback * 1.5) // 24 + 3
    started = time.perf_counter()
    try:
        source = spec.make_bars(crypto.decrypt(cfg.secrets_key, conn.credentials), cfg)
        if hourly:
            now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0, tzinfo=None)
            since = datetime.combine(first - timedelta(days=warmup), datetime.min.time())
            bars = _hourly(conn.exchange, source, sorted(symbols), since, now)
            # An hour with no trade has no bar: carry the last price so every symbol has the same hours.
            hours = sorted(t for t in set().union(*(df.index for df in bars.values())) if t < pd.Timestamp(now))
            bars = {s: df[df.index < pd.Timestamp(now)].reindex(hours).ffill().dropna() for s, df in bars.items()}
        else:
            bars = source.get_daily_bars(sorted(symbols), first - timedelta(days=warmup), end)
    except (requests.ConnectionError, requests.Timeout, httpx.TransportError, ConnectionError, TimeoutError):
        raise bad(f"could not reach {spec.name} for its price history; try again in a moment", 502)
    except Exception as e:  # noqa: BLE001 - an unknown symbol, a refused key and so on
        raise bad(f"{spec.name} did not return price history for those symbols ({type(e).__name__})")
    for s in symbols:
        if s not in bars or len(bars[s]) < strategy.lookback + MIN_DAYS:
            have = len(bars.get(s, []))
            raise bad(f"{s} has {have} {'hours' if hourly else 'days'} of price history in that period; this strategy needs at least "
                      f"{strategy.lookback + MIN_DAYS}. Choose a longer period or a shorter average.")

    used = {s: bars[s] for s in symbols}
    result = run_backtest(
        strategy, used, start_cash=cash, fee_bps=spec.fee_bps, slippage_bps=spec.slippage_bps,
        limits=RiskLimits(*(limits[f] for f in LIMIT_FIELDS), 10**9, frozenset(symbols)),
        min_trade_value=max(cfg.min_trade_value, spec.min_order_value), band=cfg.rebalance_band_pct, exits=exits)
    # Judge both from the first day the strategy could act, so the wait for history does not count against it.
    start_at = max(result.equity.index[max(0, strategy.lookback - 1)], result.equity.loc[pd.Timestamp(first):].index[0])
    equity = result.equity.loc[start_at:]
    equity = equity * (cash / float(equity.iloc[0]))  # both lines start from the same money on the first tested day
    hold = run_backtest(BuyAndHold(), {s: df.loc[start_at:] for s, df in used.items()}, start_cash=cash,
                        fee_bps=spec.fee_bps, slippage_bps=spec.slippage_bps,
                        min_trade_value=max(cfg.min_trade_value, spec.min_order_value), band=cfg.rebalance_band_pct).equity
    hold = hold.reindex(equity.index).ffill()

    trades = [t for t in result.trades if t["date"] >= stamp(start_at)]
    invested = float((equity.diff().abs() > 1e-9).mean())  # share of days its value moved at all
    step = max(1, -(-len(equity) // MAX_POINTS))
    keep = sorted(set(range(0, len(equity), step)) | {len(equity) - 1})
    points = [[stamp(equity.index[i]), round(float(equity.iloc[i]), 2), round(float(hold.iloc[i]), 2)] for i in keep]
    out = {
        "from": equity.index[0].strftime("%Y-%m-%d"), "to": equity.index[-1].strftime("%Y-%m-%d"), "days": int(len(equity)),
        "timeframe": timeframe,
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
                     "strategy": body.strategy, "timeframe": timeframe, "params": params, "symbols": symbols, "exits": body.exits or {},
                     "from": out["from"], "to": out["to"], "seconds": round(time.perf_counter() - started, 2),
                     "total_return": out["strategy"].get("total_return"), "hold_total_return": out["hold"].get("total_return")})
    return out
