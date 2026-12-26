import { useCallback, useEffect, useState } from "react";
import { Unauthorized, api, num, pct, when } from "./api";
import LineChart, { Series } from "./Chart";

type Metrics = { total_return: number; cagr: number; max_drawdown: number; sharpe: number };
type Status = {
  mode: string; strategy: string; symbols: string[];
  benchmark: string; equity: number | null; cash: number | null; last_snapshot: string | null;
  last_run: { date: string; status: string; detail: string } | null; limits: Record<string, number>;
};
type Equity = { ts: string; equity: number; benchmark_price: number | null };
type Position = { symbol: string; qty: number; avg_price: number; market_value: number };
type Order = { id: number; created_at: string; symbol: string; side: string; qty: number; status: string; filled_qty: number; filled_avg_price: number | null };
type Event = { ts: string; level: string; message: string };
type BacktestSummary = {
  id: number; created_at: string; strategy: string; params: { symbols: string[]; source: string; start: string; end: string };
  metrics: { strategy?: Metrics; benchmark?: Metrics; in_sample?: Metrics; out_of_sample?: Metrics; trades?: number };
};
type Curve = { date: string; value: number }[];
type BacktestDetail = BacktestSummary & { report: { equity: Curve; benchmark: Curve | null; halted: string | null } };

function liveSeries(rows: Equity[], benchmark: string): Series[] {
  const account = rows.map((r) => ({ t: Date.parse(r.ts), v: r.equity }));
  const first = rows.find((r) => r.benchmark_price);
  const bench = first
    ? rows.filter((r) => r.benchmark_price && Date.parse(r.ts) >= Date.parse(first.ts))
        .map((r) => ({ t: Date.parse(r.ts), v: (r.benchmark_price! / first.benchmark_price!) * first.equity }))
    : [];
  return [
    { name: "Account", color: "var(--series-1)", points: account },
    { name: `Holding ${benchmark}`, color: "var(--series-2)", points: bench },
  ];
}

const curve = (c: Curve | null) => (c ?? []).map((p) => ({ t: Date.parse(p.date), v: p.value }));

export default function Dashboard({ onSignedOut }: { onSignedOut: () => void }) {
  const [error, setError] = useState("");
  const [status, setStatus] = useState<Status | null>(null);
  const [equity, setEquity] = useState<Equity[]>([]);
  const [positions, setPositions] = useState<Position[]>([]);
  const [orders, setOrders] = useState<Order[]>([]);
  const [events, setEvents] = useState<Event[]>([]);
  const [backtests, setBacktests] = useState<BacktestSummary[]>([]);
  const [selected, setSelected] = useState<BacktestDetail | null>(null);

  const load = useCallback(async () => {
    try {
      const [st, eq, pos, ord, ev, bt] = await Promise.all([
        api<Status>("status"), api<Equity[]>("equity"), api<Position[]>("positions"),
        api<Order[]>("orders?limit=50"), api<Event[]>("events"), api<BacktestSummary[]>("backtests"),
      ]);
      setStatus(st); setEquity(eq); setPositions(pos); setOrders(ord); setEvents(ev); setBacktests(bt);
      setError("");
    } catch (e) {
      if (e instanceof Unauthorized) onSignedOut();
      else setError(String(e));
    }
  }, [onSignedOut]);

  useEffect(() => {
    load();
    const id = setInterval(load, 15000);
    return () => clearInterval(id);
  }, [load]);

  const openBacktest = async (id: number) => {
    try { setSelected(await api<BacktestDetail>(`backtests/${id}`)); } catch (e) { setError(String(e)); }
  };

  if (!status) return <p className="muted">{error || "Loading…"}</p>;

  const invested = positions.reduce((a, p) => a + p.market_value, 0);
  const first = equity[0]?.equity;
  const sinceStart = first && status.equity ? status.equity / first - 1 : null;

  return (
    <>
      <header>
        <h1>Backtests and earlier history</h1>
        <span className="badge mode">{status.mode}</span>
      </header>

      {error && <div className="notice">{error}</div>}
      <div className="notice">History of the single paper account this install traded before user accounts. Nothing here updates any more; trading now runs per connection.</div>

      <section className="tiles">
        <div className="card tile"><div className="label">Account value</div><div className="value">{num(status.equity)}</div>
          <div className="sub">{sinceStart == null ? "–" : `${sinceStart >= 0 ? "+" : ""}${pct(sinceStart)} since first record`}</div></div>
        <div className="card tile"><div className="label">Cash</div><div className="value">{num(status.cash)}</div>
          <div className="sub">{status.equity ? pct(invested / status.equity) : "–"} invested</div></div>
        <div className="card tile"><div className="label">Strategy</div><div className="value" style={{ fontSize: 18, lineHeight: "36px" }}>{status.strategy}</div>
          <div className="sub">{status.symbols.join(", ")}</div></div>
        <div className="card tile"><div className="label">Last rebalance</div>
          <div className="value" style={{ fontSize: 18, lineHeight: "36px" }}>{status.last_run ? `${status.last_run.date} · ${status.last_run.status}` : "none yet"}</div>
          <div className="sub">{status.last_run?.detail || "–"}</div></div>
      </section>

      <section className="card">
        <h2>Account value vs holding {status.benchmark}</h2>
        <LineChart series={liveSeries(equity, status.benchmark)} withTime />
      </section>

      <section className="cols">
        <div className="card">
          <h2>Positions</h2>
          <div className="scroll"><table>
            <thead><tr><th>Symbol</th><th className="num">Qty</th><th className="num">Avg price</th><th className="num">Value</th><th className="num">Weight</th></tr></thead>
            <tbody>
              {positions.map((p) => (
                <tr key={p.symbol}><td>{p.symbol}</td><td className="num">{num(p.qty, 4)}</td><td className="num">{num(p.avg_price)}</td>
                  <td className="num">{num(p.market_value)}</td><td className="num">{status.equity ? pct(p.market_value / status.equity) : "–"}</td></tr>
              ))}
              {positions.length === 0 && <tr><td colSpan={5} className="muted">No open positions.</td></tr>}
            </tbody>
          </table></div>
        </div>
        <div className="card">
          <h2>Risk limits</h2>
          <table><tbody>
            <tr><td>Largest single position</td><td className="num">{pct(status.limits.max_position_pct)}</td></tr>
            <tr><td>Total invested</td><td className="num">{pct(status.limits.max_gross_exposure_pct)}</td></tr>
            <tr><td>Daily loss before pausing</td><td className="num">{pct(status.limits.max_daily_loss_pct)}</td></tr>
            <tr><td>Drawdown before pausing</td><td className="num">{pct(status.limits.max_drawdown_pct)}</td></tr>
            <tr><td>Orders per day</td><td className="num">{status.limits.max_orders_per_day}</td></tr>
          </tbody></table>
        </div>
      </section>

      <section className="cols">
        <div className="card">
          <h2>Orders</h2>
          <div className="scroll"><table>
            <thead><tr><th>Time</th><th>Symbol</th><th>Side</th><th className="num">Qty</th><th className="num">Fill price</th><th>Status</th></tr></thead>
            <tbody>
              {orders.map((o) => (
                <tr key={o.id}><td>{when(o.created_at)}</td><td>{o.symbol}</td><td>{o.side}</td><td className="num">{num(o.filled_qty || o.qty, 4)}</td>
                  <td className="num">{num(o.filled_avg_price)}</td><td>{o.status}</td></tr>
              ))}
              {orders.length === 0 && <tr><td colSpan={6} className="muted">No orders yet.</td></tr>}
            </tbody>
          </table></div>
        </div>
        <div className="card">
          <h2>Activity</h2>
          <ul className="events">
            {events.map((e, i) => <li key={i}><time>{when(e.ts)}</time>{e.message}</li>)}
            {events.length === 0 && <li className="muted">Nothing yet.</li>}
          </ul>
        </div>
      </section>

      <section className="card">
        <h2>Backtests</h2>
        <div className="scroll"><table>
          <thead><tr><th>#</th><th>Strategy</th><th>Data</th><th>Period</th><th className="num">Return</th><th className="num">Benchmark</th>
            <th className="num">Out-of-sample</th><th className="num">Max drawdown</th><th className="num">Sharpe</th><th className="num">Trades</th></tr></thead>
          <tbody>
            {backtests.map((b) => (
              <tr key={b.id} className={`selectable ${selected?.id === b.id ? "selected" : ""}`} onClick={() => openBacktest(b.id)}>
                <td>{b.id}</td><td>{b.strategy}</td><td>{b.params.source}</td><td>{b.params.start} to {b.params.end}</td>
                <td className="num">{pct(b.metrics.strategy?.total_return)}</td><td className="num">{pct(b.metrics.benchmark?.total_return)}</td>
                <td className="num">{pct(b.metrics.out_of_sample?.total_return)}</td><td className="num">{pct(b.metrics.strategy?.max_drawdown)}</td>
                <td className="num">{num(b.metrics.strategy?.sharpe)}</td><td className="num">{b.metrics.trades ?? "–"}</td>
              </tr>
            ))}
            {backtests.length === 0 && <tr><td colSpan={10} className="muted">None yet. Run one with: docker compose run --rm runner python -m autotrader.backtest</td></tr>}
          </tbody>
        </table></div>
        {selected && (
          <div style={{ marginTop: 16 }}>
            <h2>Backtest #{selected.id}: {selected.strategy} on {selected.params.symbols.join(", ")}</h2>
            {selected.params.source === "synthetic" && <div className="notice" style={{ marginBottom: 10 }}>Synthetic prices: this run tests the software, not the strategy.</div>}
            {selected.report.halted && <div className="notice" style={{ marginBottom: 10 }}>Trading halted {selected.report.halted}</div>}
            <LineChart series={[
              { name: selected.strategy, color: "var(--series-1)", points: curve(selected.report.equity) },
              { name: "Benchmark", color: "var(--series-2)", points: curve(selected.report.benchmark) },
            ]} />
          </div>
        )}
      </section>
    </>
  );
}
