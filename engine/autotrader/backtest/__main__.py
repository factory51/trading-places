"""Run a backtest and store the report for the dashboard.

    python -m autotrader.backtest --strategy ma_trend --source synthetic
    python -m autotrader.backtest --strategy ma_trend --source alpaca --start 2016-01-01
"""
from __future__ import annotations

import argparse
import json
from datetime import date, timedelta

from ..config import get_settings
from ..data.sources import CachedBars, CsvBars, SyntheticBars
from ..db import BacktestRow, make_session_factory
from ..risk.guard import RiskLimits
from ..strategies.library import STRATEGIES, make_strategy
from ..strategies.exits import ExitRules
from .engine import run_backtest


def main() -> None:
    s = get_settings()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--strategy", default=s.strategy, choices=sorted(STRATEGIES))
    p.add_argument("--symbols", default=s.symbols)
    p.add_argument("--benchmark", default=s.benchmark)
    p.add_argument("--source", default="alpaca", choices=["alpaca", "csv", "synthetic"])
    p.add_argument("--csv-dir", default="./csv")
    p.add_argument("--start", default="2016-01-01")
    p.add_argument("--end", default=str(date.today() - timedelta(days=1)))
    p.add_argument("--cash", type=float, default=1000.0)
    p.add_argument("--fee-bps", type=float, default=0.0)
    p.add_argument("--slippage-bps", type=float, default=5.0)
    p.add_argument("--split", type=float, default=0.7, help="fraction of history treated as in-sample")
    p.add_argument("--params", default="{}", help='strategy parameters as JSON, e.g. \'{"window": 100}\'')
    p.add_argument("--take-profit", type=float, help="sell a holding this far above its cost, e.g. 0.03 for 3%%")
    p.add_argument("--stop-loss", type=float, help="sell a holding this far below its cost, e.g. 0.05 for 5%%")
    p.add_argument("--max-hold-days", type=int, help="sell a holding after this many days")
    p.add_argument("--rebuy-wait-days", type=int, default=0, help="days to stay out of a symbol after such a sale")
    p.add_argument("--with-halts", action="store_true", help="stop trading when a loss limit is hit, as live does")
    p.add_argument("--no-limits", action="store_true", help="skip the risk guard entirely")
    p.add_argument("--no-save", action="store_true")
    a = p.parse_args()

    symbols = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    start, end = date.fromisoformat(a.start), date.fromisoformat(a.end)
    if a.source == "synthetic":
        source = SyntheticBars()
    elif a.source == "csv":
        source = CsvBars(a.csv_dir)
    else:
        from ..brokers.alpaca_paper import AlpacaBars

        source = CachedBars(AlpacaBars(s.alpaca_paper_key, s.alpaca_paper_secret, s.alpaca_data_feed), s.data_dir)

    wanted = sorted(set(symbols) | {a.benchmark})
    bars = source.get_daily_bars(wanted, start, end)
    params = json.loads(a.params)
    limits = None
    if not a.no_limits:
        limits = RiskLimits(
            s.max_position_pct, s.max_gross_exposure_pct, s.max_daily_loss_pct,
            s.max_drawdown_pct, 10**9, frozenset(symbols),
        )
    result = run_backtest(
        make_strategy(a.strategy, **params),
        {x: bars[x] for x in symbols},
        start_cash=a.cash,
        fee_bps=a.fee_bps,
        slippage_bps=a.slippage_bps,
        limits=limits,
        enforce_halts=a.with_halts,
        min_trade_value=s.min_trade_value,
        band=s.rebalance_band_pct,
        benchmark=bars[a.benchmark],
        split=a.split,
        exits=ExitRules(a.take_profit, a.stop_loss, a.max_hold_days, a.rebuy_wait_days),
    )

    m = result.metrics
    print(f"\n{a.strategy} on {','.join(symbols)}  [{a.source} data, {a.start} to {a.end}]")
    if a.source == "synthetic":
        print("SYNTHETIC DATA: these numbers test the software, not the strategy.")
    print(f"{'':16}{'return':>10}{'CAGR':>9}{'max DD':>9}{'Sharpe':>8}")
    for label, key in [("strategy", "strategy"), (f"hold {a.benchmark}", "benchmark"),
                       ("in-sample", "in_sample"), ("out-of-sample", "out_of_sample")]:
        r = m.get(key)
        if r:
            print(f"{label:16}{r['total_return']:>10.1%}{r['cagr']:>9.1%}{r['max_drawdown']:>9.1%}{r['sharpe']:>8.2f}")
    print(f"trades: {m['trades']}   fees: {m['fees']:.2f}   orders rejected by risk guard: {result.rejections}"
          + (f"   sales by exit rules: {m['exits']}" if "exits" in m else ""))
    if result.halted:
        print(f"HALTED {result.halted}")

    if not a.no_save:
        run_params = {
            "symbols": symbols, "benchmark": a.benchmark, "source": a.source, "start": a.start, "end": a.end,
            "cash": a.cash, "fee_bps": a.fee_bps, "slippage_bps": a.slippage_bps, "strategy_params": params,
        }
        with make_session_factory(s.database_url)() as session:
            row = BacktestRow(strategy=a.strategy, params=run_params, report=result.to_report())
            session.add(row)
            session.commit()
            print(f"saved as backtest #{row.id}")


if __name__ == "__main__":
    main()
