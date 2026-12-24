import { useCallback, useEffect, useState } from "react";
import LineChart, { Series } from "./Chart";

const TOKEN_KEY = "autotrader-token";
const pct = (v?: number | null) => (v == null || Number.isNaN(v) ? "–" : (v * 100).toFixed(1) + "%");
const num = (v?: number | null, d = 2) =>
  v == null ? "–" : v.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
const when = (s: string) => new Date(s).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

class Unauthorized extends Error {}

async function api<T>(path: string, token: string, method = "GET"): Promise<T> {
  const r = await fetch(`/api/${path}`, { method, headers: { Authorization: `Bearer ${token}` } });
  if (r.status === 401) throw new Unauthorized();
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}

type Metrics = { total_return: number; cagr: number; max_drawdown: number; sharpe: number };
type Status = {
  mode: string; state: "running" | "paused" | "killed"; pause_reason: string; strategy: string; symbols: string[];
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

function Login({ onToken, failed }: { onToken: (t: string) => void; failed: boolean }) {
  const [value, setValue] = useState("");
  return (
    <form className="login card" onSubmit={(e) => { e.preventDefault(); onToken(value.trim()); }}>
      <h1 style={{ margin: 0, fontSize: 18 }}>Autotrader</h1>
      <label htmlFor="token" className="muted">Dashboard token (DASHBOARD_TOKEN in .env)</label>
      <input id="token" type="password" autoComplete="current-password" value={value} onChange={(e) => setValue(e.target.value)} autoFocus />
      {failed && <div className="notice">That token was not accepted.</div>}
      <button className="primary" disabled={!value.trim()}>Sign in</button>
    </form>
  );
}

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

export default function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem(TOKEN_KEY) ?? "");
  const [failed, setFailed] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState<Status | null>(null);
  const [equity, setEquity] = useState<Equity[]>([]);
  const [positions, setPositions] = useState<Position[]>([]);
  const [orders, setOrders] = useState<Order[]>([]);
  const [events, setEvents] = useState<Event[]>([]);
  const [backtests, setBacktests] = useState<BacktestSummary[]>([]);
  const [selected, setSelected] = useState<BacktestDetail | null>(null);

  const signOut = useCallback((bad: boolean) => {
    sessionStorage.removeItem(TOKEN_KEY);
    setToken(""); setFailed(bad); setStatus(null);
  }, []);

  const load = useCallback(async () => {
    if (!token) return;
    try {
      const [st, eq, pos, ord, ev, bt] = await Promise.all([
        api<Status>("status", token), api<Equity[]>("equity", token), api<Position[]>("positions", token),
        api<Order[]>("orders?limit=50", token), api<Event[]>("events", token), api<BacktestSummary[]>("backtests", token),
      ]);
      sessionStorage.setItem(TOKEN_KEY, token);
      setStatus(st); setEquity(eq); setPositions(pos); setOrders(ord); setEvents(ev); setBacktests(bt);
      setError(""); setFailed(false);
    } catch (e) {
      if (e instanceof Unauthorized) signOut(true);
      else setError(String(e));
    }
  }, [token, signOut]);

  useEffect(() => {
    load();
    const id = setInterval(load, 15000);
    return () => clearInterval(id);
  }, [load]);

  const act = async (action: string, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return;
    try { await api(`control/${action}`, token, "POST"); } catch (e) { setError(String(e)); }
    load();
  };
  const openBacktest = async (id: number) => {
    try { setSelected(await api<BacktestDetail>(`backtests/${id}`, token)); } catch (e) { setError(String(e)); }
  };

  if (!token || (!status && failed)) return <Login onToken={(t) => { setFailed(false); setToken(t); }} failed={failed} />;
  if (!status) return <main><p className="muted">{error || "Loading…"}</p></main>;

  const invested = positions.reduce((a, p) => a + p.market_value, 0);
  const first = equity[0]?.equity;
  const sinceStart = first && status.equity ? status.equity / first - 1 : null;
  const stateLabel = { running: "Running", paused: "Paused", killed: "Kill switch on" }[status.state];

  return (
    <main>
      <header>
        <h1>Autotrader</h1>
        <span className="badge mode">{status.mode}</span>
        <span className={`badge ${status.state}`}><span className="dot" />{stateLabel}</span>
        {status.state === "running" && <button onClick={() => act("pause")}>Pause</button>}
        {status.state === "paused" && <button onClick={() => act("resume")}>Resume</button>}
        {status.state === "killed"
          ? <button onClick={() => act("clear-kill", "Clear the kill switch? Trading stays paused until you press Resume.")}>Clear kill switch</button>
          : <button className="danger" onClick={() => act("kill", "Cancel all open orders and stop placing new ones?")}>Kill switch</button>}
        <button onClick={() => signOut(false)}>Sign out</button>
      </header>

      {error && <div className="notice">{error}</div>}
      {status.state === "paused" && status.pause_reason && <div className="notice">Paused: {status.pause_reason}</div>}
      {status.equity == null && (
        <div className="notice">No account data yet. The runner records it once Alpaca paper keys are set in .env and it has been restarted.</div>
      )}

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
    </main>
  );
}
