import { FormEvent, ReactNode, useCallback, useEffect, useState } from "react";
import {
  BacktestResult, Catalogue, Connection, Decision, EquityData, Exchange, Instance, InstanceSummary, OrderRow, Summary, Unauthorized,
  api, message, num, pct, signed, when,
} from "./api";
import LineChart from "./Chart";

type Fail = (e: unknown) => void;
const SERIES = 8; // the palette's fixed slots; a strategy keeps its slot

export function TextField(p: { id: string; label: string; type?: string; value: string; onChange: (v: string) => void; hint?: string; autoComplete?: string; disabled?: boolean }) {
  return (
    <div className="field">
      <label htmlFor={p.id}>{p.label}</label>
      <input id={p.id} type={p.type ?? "text"} value={p.value} autoComplete={p.autoComplete ?? "off"} disabled={p.disabled}
        onChange={(e) => p.onChange(e.target.value)} />
      {p.hint && <span className="muted hint">{p.hint}</span>}
    </div>
  );
}

const linkify = (text: string) => text.split(/(https?:\/\/[^\s]+)/).map((part, i) =>
  /^https?:\/\//.test(part) ? <a key={i} href={part} target="_blank" rel="noreferrer noopener">{part.replace(/^https?:\/\//, "")}</a> : part);

/** Runs an action and reports a failure next to the control that caused it. */
function useAction(fail: Fail, after: () => void) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const run = async (fn: () => Promise<unknown>, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return false;
    setBusy(true); setError("");
    try { await fn(); after(); return true; }
    catch (e) { if (e instanceof Unauthorized) fail(e); else setError(message(e)); return false; }
    finally { setBusy(false); }
  };
  return { error, busy, run, setError };
}

function connectionState(c: Connection): [string, string] {
  if (c.killed) return ["killed", "Kill switch on"];
  if (c.paused) return ["paused", "Paused"];
  if (c.status !== "ok") return ["paused", "Needs attention"];
  return ["running", "Running"];
}

function instanceState(i: Instance): [string, string] {
  if (i.paused) return ["paused", "Paused"];
  if (!i.enabled) return ["", "Stopped"];
  if (i.wind_down) return ["paused", "Winding down"];
  return ["running", "Running"];
}

const Badge = ({ state }: { state: [string, string] }) => <span className={`badge ${state[0]}`}><span className="dot" />{state[1]}</span>;

// ------------------------------------------------------------- connect form
export function ConnectForm({ fail, onDone, title, intro }: { fail: Fail; onDone: () => void; title: string; intro?: ReactNode }) {
  const [exchanges, setExchanges] = useState<Exchange[]>([]);
  const [exchangeId, setExchangeId] = useState("");
  const [creds, setCreds] = useState<Record<string, string>>({});
  const [label, setLabel] = useState(""); const [budget, setBudget] = useState("");
  const act = useAction(fail, onDone);

  useEffect(() => {
    api<Exchange[]>("exchanges").then((list) => { setExchanges(list); setExchangeId(list[0]?.id ?? ""); }).catch(fail);
  }, [fail]);
  const exchange = exchanges.find((x) => x.id === exchangeId);
  if (!exchange) return <p className="muted">Loading…</p>;
  const amount = budget.trim() === "" ? 0 : Number(budget);
  const ready = exchange.fields.every((f) => (creds[f.name] ?? "").trim()) && Number.isFinite(amount) && amount >= 0;

  return (
    <section className="card narrow">
      <h2>{title}</h2>
      {intro}
      {exchanges.length > 1 && (
        <div className="field">
          <label htmlFor="exchange">Exchange</label>
          <select id="exchange" value={exchangeId} onChange={(e) => { setExchangeId(e.target.value); setCreds({}); }}>
            {exchanges.map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}
          </select>
        </div>
      )}
      {exchange.setup_steps.length > 0 && <ol className="steps">{exchange.setup_steps.map((s, i) => <li key={i}>{linkify(s)}</li>)}</ol>}
      <form className="stack" onSubmit={(e) => { e.preventDefault(); act.run(() => api("connections", "POST", { exchange: exchange.id, label, credentials: creds, budget: amount })); }}>
        {exchange.fields.map((f) => (
          <TextField key={f.name} id={`cred-${f.name}`} label={f.label} type={f.secret ? "password" : "text"}
            value={creds[f.name] ?? ""} onChange={(v) => setCreds({ ...creds, [f.name]: v })} />
        ))}
        <TextField id="conn-label" label="Name (optional)" value={label} onChange={setLabel} />
        <TextField id="conn-budget" label={`Budget (${exchange.currency})`} value={budget} onChange={setBudget}
          hint="The most your strategies may use on this exchange. It cannot be more than the account holds; leave it empty to set it later." />
        {act.error && <div className="notice">{act.error}</div>}
        <button className="primary" disabled={!ready || act.busy}>{act.busy ? "Checking keys…" : "Check keys and connect"}</button>
      </form>
    </section>
  );
}

type Legacy = { available: boolean; exchange?: string; currency?: string; strategy?: string; symbols?: string[]; orders?: number; starting_value?: number | null };

/** Shown to the admin when this install already trades a paper account from its .env file. */
export function LegacyImport({ fail, onDone }: { fail: Fail; onDone: () => void }) {
  const [info, setInfo] = useState<Legacy | null>(null);
  const [budget, setBudget] = useState("");
  const act = useAction(fail, onDone);
  useEffect(() => {
    api<Legacy>("admin/legacy").then((l) => { setInfo(l); setBudget(l.starting_value ? String(Math.floor(l.starting_value)) : ""); }).catch(fail);
  }, [fail]);
  if (!info?.available) return null;
  const amount = budget.trim() === "" ? null : Number(budget);
  return (
    <section className="card narrow">
      <h2>Bring over the account this install already trades</h2>
      <p>This install has been paper trading <b>{info.strategy}</b> on {info.symbols?.join(", ")} with the {info.exchange} keys in its settings file. Importing makes that account your first connection, with the same strategy on 100% of the budget, its {info.orders} past order{info.orders === 1 ? "" : "s"}, its holdings and its history. Trading carries on where it left off.</p>
      <form className="stack" onSubmit={(e) => { e.preventDefault(); act.run(() => api("admin/legacy/import", "POST", { budget: amount })); }}>
        <TextField id="legacy-budget" label={`Budget (${info.currency})`} value={budget} onChange={setBudget}
          hint="The value the account started with keeps the strategy's figures the same as the account's. A smaller budget makes the strategy sell down to fit it." />
        {act.error && <div className="notice">{act.error}</div>}
        <button className="primary" disabled={act.busy || (amount !== null && !(amount >= 0))}>{act.busy ? "Importing…" : "Import this account"}</button>
      </form>
    </section>
  );
}

// ----------------------------------------------------------- shared loading
export function useConnections(fail: Fail) {
  const [list, setList] = useState<Connection[] | null>(null);
  const load = useCallback(() => { api<Connection[]>("connections").then(setList).catch(fail); }, [fail]);
  useEffect(load, [load]);
  return { list, load };
}

export function ConnectionPicker({ list, value, onChange }: { list: Connection[]; value: number; onChange: (id: number) => void }) {
  if (list.length < 2) return null;
  return (
    <label className="muted">Connection{" "}
      <select value={value} onChange={(e) => onChange(Number(e.target.value))}>
        {list.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
      </select>
    </label>
  );
}

// ---------------------------------------------------------------- dashboard
const RANGES: [number, string][] = [[1, "1 day"], [7, "7 days"], [30, "30 days"], [0, "All"]];

export function TradingDashboard({ connectionId, fail, picker }: { connectionId: number; fail: Fail; picker: ReactNode }) {
  const [summary, setSummary] = useState<Summary | null>(null);
  const [equity, setEquity] = useState<EquityData | null>(null);
  const [orders, setOrders] = useState<OrderRow[]>([]);
  const [days, setDays] = useState(7);
  const load = useCallback(async () => {
    try {
      const [s, e, o] = await Promise.all([
        api<Summary>(`connections/${connectionId}/summary`), api<EquityData>(`connections/${connectionId}/equity?days=${days}`),
        api<OrderRow[]>(`connections/${connectionId}/orders?limit=50`)]);
      setSummary(s); setEquity(e); setOrders(o);
    } catch (e) { fail(e); }
  }, [connectionId, days, fail]);
  useEffect(() => {
    load();
    const id = setInterval(load, 30000);
    return () => clearInterval(id);
  }, [load]);
  const act = useAction(fail, load);

  if (!summary || !equity) return <p className="muted">Loading…</p>;
  const c = summary.connection;
  const cur = c.currency;
  const inStrategies = summary.instances.reduce((a, i) => a + i.equity, 0);
  const allocated = summary.instances.reduce((a, i) => a + i.allocated, 0);
  const profit = inStrategies - allocated;
  const doConn = (action: string, confirmText?: string) => act.run(() => api(`connections/${c.id}/actions/${action}`, "POST"), confirmText);
  const doInst = (i: Instance, action: string) => act.run(() => api(`instances/${i.id}/actions/${action}`, "POST"));
  const holdings = summary.instances.flatMap((i) => i.positions.map((p) => ({ ...p, strategy: i.name, key: `${i.id}-${p.symbol}` })));
  const series = equity.instances.slice(0, SERIES).map((s, n) => ({
    name: s.name, color: `var(--series-${n + 1})`, points: s.points.filter((p) => p[2] !== null).map(([t, , profit]) => ({ t, v: profit as number })),
  }));

  return (
    <>
      <header>
        <h1>{c.label}</h1>
        {picker}
        <span className="badge mode">paper</span>
        <Badge state={connectionState(c)} />
        {!c.killed && (c.paused
          ? <button disabled={act.busy} onClick={() => doConn("resume")}>Resume</button>
          : <button disabled={act.busy} onClick={() => doConn("pause")}>Pause all</button>)}
        {c.killed
          ? <button disabled={act.busy} onClick={() => doConn("clear-kill", "Clear the kill switch? Trading stays paused until you press Resume.")}>Clear kill switch</button>
          : <button className="danger" disabled={act.busy} onClick={() => doConn("kill", "Cancel all open orders on this connection and stop placing new ones?")}>Kill switch</button>}
      </header>

      {act.error && <div className="notice">{act.error}</div>}
      {c.paused && c.pause_reason && <div className="notice">Paused: {c.pause_reason}</div>}
      {c.status !== "ok" && <div className="notice">The exchange did not accept this connection's keys: {c.status_detail}</div>}
      {summary.instances.length === 0 && <div className="notice">No strategies yet, so nothing is traded. Add one under Strategies.</div>}

      <section className="tiles">
        <div className="card tile"><div className="label">Account value at the exchange</div>
          <div className="value">{summary.account ? num(summary.account.equity) : "–"}</div>
          <div className="sub">{summary.account ? `${cur} · ${when(summary.account.ts)}` : "waiting for the runner"}</div></div>
        <div className="card tile"><div className="label">Budget</div>
          <div className="value">{num(c.budget)}</div><div className="sub">{num(summary.unallocated)} {cur} not given to a strategy</div></div>
        <div className="card tile"><div className="label">Value of strategies</div>
          <div className="value">{num(inStrategies)}</div><div className="sub">{num(allocated)} {cur} put in</div></div>
        <div className="card tile"><div className="label">Profit or loss</div>
          <div className="value">{signed(profit)}</div><div className="sub">{allocated ? signed((profit / allocated) * 100) + "%" : "–"} of what was put in</div></div>
      </section>

      <section className="card">
        <h2>Profit or loss of each strategy ({cur})</h2>
        <div className="filters">
          <label className="muted">Period{" "}
            <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
              {RANGES.map(([d, label]) => <option key={d} value={d}>{label}</option>)}
            </select>
          </label>
        </div>
        <LineChart series={series} withTime showLegend />
        {equity.instances.length > SERIES && <p className="muted">Only the first {SERIES} strategies are drawn; all are in the table below.</p>}
      </section>

      <section className="card">
        <h2>Strategies</h2>
        <div className="scroll"><table>
          <thead><tr><th>Strategy</th><th className="num">Share</th><th className="num">Put in</th><th className="num">Value</th>
            <th className="num">Profit or loss</th><th className="num">Cash</th><th>State</th><th>Last rebalance</th><th /></tr></thead>
          <tbody>
            {summary.instances.map((i: InstanceSummary, n) => (
              <tr key={i.id}>
                <td>{n < SERIES && <i className="swatch" style={{ background: `var(--series-${n + 1})` }} />}{i.name}</td>
                <td className="num">{pct(i.allocation_pct)}</td><td className="num">{num(i.allocated)}</td>
                <td className="num">{num(i.equity)}</td>
                <td className="num">{signed(i.profit)}{i.allocated ? ` (${signed((i.profit / i.allocated) * 100)}%)` : ""}</td>
                <td className="num">{num(i.cash)}</td>
                <td title={i.pause_reason}>{instanceState(i)[1]}{i.paused && i.pause_reason ? `: ${i.pause_reason}` : ""}</td>
                <td className="muted">{i.last_run ? `${i.last_run.date} · ${i.last_run.status}${i.last_run.detail ? ` · ${i.last_run.detail}` : ""}` : "none yet"}</td>
                <td>{i.enabled && (i.paused
                  ? <button disabled={act.busy} onClick={() => doInst(i, "resume")}>Resume</button>
                  : <button disabled={act.busy} onClick={() => doInst(i, "pause")}>Pause</button>)}</td>
              </tr>
            ))}
            {summary.instances.length === 0 && <tr><td colSpan={9} className="muted">None yet.</td></tr>}
          </tbody>
        </table></div>
      </section>

      <section className="cols">
        <div className="card">
          <h2>Holdings by strategy</h2>
          <div className="scroll"><table>
            <thead><tr><th>Strategy</th><th>Symbol</th><th className="num">Qty</th><th className="num">Avg price</th><th className="num">Price</th><th className="num">Value</th><th className="num">Gain</th></tr></thead>
            <tbody>
              {holdings.map((p) => (
                <tr key={p.key}><td>{p.strategy}</td><td>{p.symbol}</td><td className="num">{num(p.qty, 4)}</td><td className="num">{num(p.avg_price)}</td>
                  <td className="num">{num(p.price)}</td><td className="num">{num(p.market_value)}</td><td className="num">{signed(p.unrealised)}</td></tr>
              ))}
              {holdings.length === 0 && <tr><td colSpan={7} className="muted">Nothing held.</td></tr>}
            </tbody>
          </table></div>
        </div>
        <div className="card">
          <h2>Orders</h2>
          <div className="scroll tall"><table>
            <thead><tr><th>Time</th><th>Strategy</th><th>Symbol</th><th>Side</th><th className="num">Qty</th><th className="num">Fill price</th><th>Status</th></tr></thead>
            <tbody>
              {orders.map((o) => (
                <tr key={o.id}><td>{when(o.created_at)}</td><td>{o.strategy}</td><td>{o.symbol}</td><td>{o.side}</td>
                  <td className="num">{num(o.filled_qty || o.qty, 4)}</td><td className="num">{num(o.filled_avg_price)}</td><td>{o.status}</td></tr>
              ))}
              {orders.length === 0 && <tr><td colSpan={7} className="muted">No orders yet.</td></tr>}
            </tbody>
          </table></div>
        </div>
      </section>
    </>
  );
}

// --------------------------------------------------------------- strategies
const LIMITS: [keyof Instance & string, string][] = [
  ["max_position_pct", "Largest single position (% of slice)"], ["max_gross_exposure_pct", "Most of the slice invested (%)"],
  ["max_daily_loss_pct", "Daily loss that pauses it (%)"], ["max_drawdown_pct", "Fall from peak that pauses it (%)"],
];
const asPct = (v: number) => String(Math.round(v * 10000) / 100);

function StrategyForm({ connection, existing, catalogue, exchange, free, fail, onDone, onCancel }: {
  connection: Connection; existing?: Instance; catalogue: Catalogue; exchange?: Exchange; free: number; fail: Fail; onDone: () => void; onCancel: () => void;
}) {
  const [strategy, setStrategy] = useState(existing?.strategy ?? catalogue.strategies[0].id);
  const spec = catalogue.strategies.find((s) => s.id === strategy)!;
  const [name, setName] = useState(existing?.name ?? "");
  const [params, setParams] = useState<Record<string, string>>(
    Object.fromEntries(Object.entries(existing?.params ?? {}).map(([k, v]) => [k, String(v)])));
  const [symbols, setSymbols] = useState((existing?.symbols ?? exchange?.default_symbols ?? []).join(", "));
  const [share, setShare] = useState(existing ? asPct(existing.allocation_pct) : asPct(Math.min(free, 1)));
  const ceil = catalogue.limit_ceilings;
  const [limits, setLimits] = useState<Record<string, string>>(
    Object.fromEntries(LIMITS.map(([k]) => [k, asPct(existing ? (existing[k] as number) : ceil[k])])));
  const [maxOrders, setMaxOrders] = useState(String(existing?.max_orders_per_day ?? ceil.max_orders_per_day));
  const [exits, setExits] = useState<Record<string, string>>(Object.fromEntries(Object.entries(catalogue.exit_settings).map(
    ([k, r]) => [k, existing?.exits[k] === undefined ? "" : r.type === "pct" ? asPct(existing.exits[k]) : String(existing.exits[k])])));
  const act = useAction(fail, onDone);
  const id = existing ? `s${existing.id}` : "new";
  const shareN = Number(share) / 100;

  const [timeframe, setTimeframe] = useState<"1d" | "1h">(existing?.timeframe ?? "1d");
  const hourly = timeframe === "1h";
  const canHourly = (exchange?.timeframes ?? []).includes("1h");
  const mostOrders = ceil.max_orders_per_day * (hourly ? catalogue.hourly_order_factor : 1);
  const perBar = (text: string) => (hourly ? text.replace("(days)", "(hours)") : text);
  const changeTimeframe = (v: "1d" | "1h") => {
    setTimeframe(v); setTested(null);
    setYears(v === "1h" ? "0.25" : "5");
    // Until the user has chosen a number of their own, keep the order limit at the most allowed.
    if (Number(maxOrders) === mostOrders) setMaxOrders(String(ceil.max_orders_per_day * (v === "1h" ? catalogue.hourly_order_factor : 1)));
  };
  const [years, setYears] = useState(existing?.timeframe === "1h" ? "0.25" : "5");
  const [tested, setTested] = useState<BacktestResult | null>(null);
  const test = useAction(fail, () => undefined);
  const runTest = () => test.run(async () => {
    setTested(null);
    setTested(await api<BacktestResult>(`connections/${connection.id}/backtest`, "POST", { ...build(), years: Number(years) }));
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const body = build();
    act.run(() => existing ? api(`instances/${existing.id}`, "PATCH", body) : api(`connections/${connection.id}/instances`, "POST", body));
  };
  const build = () => {
    const body = {
      name, strategy, timeframe,
      params: Object.fromEntries(Object.entries(spec.params).map(([k, r]) => [k, params[k] === undefined || params[k] === "" ? r.default : Number(params[k])])),
      symbols: symbols.split(/[\s,]+/).filter(Boolean), allocation_pct: shareN,
      ...Object.fromEntries(LIMITS.map(([k]) => [k, Number(limits[k]) / 100])), max_orders_per_day: Number(maxOrders),
      exits: Object.fromEntries(Object.entries(catalogue.exit_settings).filter(([k]) => exits[k].trim() !== "")
        .map(([k, r]) => [k, r.type === "pct" ? Number(exits[k]) / 100 : Number(exits[k])])),
    };
    return body;
  };

  return (
    <form className="stack" onSubmit={submit}>
      {!existing && (
        <div className="field">
          <label htmlFor={`${id}-strategy`}>Strategy</label>
          <select id={`${id}-strategy`} value={strategy} onChange={(e) => { setStrategy(e.target.value); setParams({}); }}>
            {catalogue.strategies.map((s) => <option key={s.id} value={s.id}>{s.label}</option>)}
          </select>
          {spec.how.map((text, n) => <span key={n} className="muted hint">{text}</span>)}
        </div>
      )}
      {canHourly && (
        <div className="field">
          <label htmlFor={`${id}-tf`}>How often it trades</label>
          <select id={`${id}-tf`} value={timeframe} onChange={(e) => changeTimeframe(e.target.value as "1d" | "1h")}>
            <option value="1d">Once a day</option><option value="1h">Every hour</option>
          </select>
          <span className="muted hint">{hourly
            ? "It decides a couple of minutes after each hour, on hourly prices. Every length below then counts hours, not days: an average of 200 means 200 hours, a little over 8 days. Trades are far more frequent, and so are the fees."
            : "It decides once a day, shortly after midnight UTC, on daily prices."}</span>
        </div>
      )}
      <div className="grid2">
        <TextField id={`${id}-name`} label="Name" value={name} onChange={setName} hint={existing ? undefined : `Leave empty for "${spec.label}"`} />
        <TextField id={`${id}-share`} label="Share of the budget (%)" value={share} onChange={setShare}
          hint={Number.isFinite(shareN) ? `${num(connection.budget * shareN)} ${connection.currency} of ${num(connection.budget)}. Up to ${asPct(free)}% is available.` : undefined} />
        {Object.entries(spec.params).map(([k, r]) => (
          <TextField key={k} id={`${id}-p-${k}`} label={perBar(r.label)} value={params[k] ?? String(r.default)} onChange={(v) => setParams({ ...params, [k]: v })}
            hint={`${r.help} Allowed: ${r.min} to ${r.max}.`} />
        ))}
      </div>
      <TextField id={`${id}-symbols`} label="Symbols it may trade" value={symbols} onChange={setSymbols} hint={`Separated by commas. ${exchange?.symbol_hint || "For example SPY, QQQ"}.`} />
      <details open={Object.keys(existing?.exits ?? {}).length > 0}>
        <summary>Taking profit and cutting losses</summary>
        <p className="muted hint" style={{ marginTop: 10 }}>Optional rules on top of the strategy, checked once a day against the latest close and measured from what each holding cost. Leave a box empty to switch that rule off.</p>
        <div className="grid2">
          {Object.entries(catalogue.exit_settings).map(([k, r]) => (
            <TextField key={k} id={`${id}-x-${k}`} label={r.label} value={exits[k]} onChange={(v) => setExits({ ...exits, [k]: v })} hint={r.help} />
          ))}
        </div>
      </details>
      <details>
        <summary>Risk limits</summary>
        <div className="grid2" style={{ marginTop: 10 }}>
          {LIMITS.map(([k, label]) => (
            <TextField key={k} id={`${id}-${k}`} label={label} value={limits[k]} onChange={(v) => setLimits({ ...limits, [k]: v })} hint={`At most ${asPct(ceil[k])}`} />
          ))}
          <TextField id={`${id}-orders`} label="Orders per day" value={maxOrders} onChange={setMaxOrders} hint={`At most ${mostOrders}`} />
        </div>
      </details>
      <div className="backtest">
        <div className="row">
          <button type="button" onClick={runTest} disabled={test.busy}>{test.busy ? "Testing…" : "Test on past prices"}</button>
          <label className="muted">over the last{" "}
            <select value={years} onChange={(e) => setYears(e.target.value)}>
              {hourly
                ? <><option value="0.0834">month</option><option value="0.25">3 months</option><option value="0.5">6 months</option><option value="1">year</option></>
                : <><option value="1">year</option><option value="3">3 years</option><option value="5">5 years</option><option value="10">10 years</option></>}
            </select>
          </label>
          <span className="muted hint">Runs these exact settings on real past prices. Nothing is saved or traded.{hourly ? " The first hourly test of a set of symbols can take up to a minute while prices download; repeats are quick." : ""}</span>
        </div>
        {test.error && <div className="notice">{test.error}</div>}
        {tested && <BacktestReport r={tested} />}
      </div>
      {existing && <p className="muted hint">Changing the share or the symbols takes effect at the next rebalance: the strategy buys or sells to fit.</p>}
      {act.error && <div className="notice">{act.error}</div>}
      <div className="row">
        <button className="primary" disabled={act.busy}>{existing ? "Save changes" : "Add strategy"}</button>
        <button type="button" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

const share = (v: number | null) => (v === null ? "–" : signed(v * 100, 1) + "%");

/** What the settings in the form would have done on past prices, beside simply holding the same symbols. */
function BacktestReport({ r }: { r: BacktestResult }) {
  const series = [
    { name: "These settings", color: "var(--series-1)", points: r.points.map(([d, v]) => ({ t: Date.parse(d), v })) },
    { name: "Just holding the same symbols", color: "var(--series-2)", points: r.points.map(([d, , v]) => ({ t: Date.parse(d), v })) },
  ];
  const ahead = r.strategy.end_value - r.hold.end_value;
  const rows: [string, BacktestResult["strategy"]][] = [["These settings", r.strategy], ["Just holding the same symbols", r.hold]];
  return (
    <div className="report">
      <p>
        From {r.from} to {r.to}, {num(r.start_cash)} {r.currency} would have become <strong>{num(r.strategy.end_value)}</strong>.
        Simply holding the same symbols would have made it {num(r.hold.end_value)}, which is {num(Math.abs(ahead))} {ahead >= 0 ? "less" : "more"}.
      </p>
      <div className="scroll"><table>
        <thead><tr><th /><th className="num">End value</th><th className="num">Total</th><th className="num">Per year</th><th className="num">Worst fall</th></tr></thead>
        <tbody>
          {rows.map(([label, m]) => (
            <tr key={label}><td>{label}</td><td className="num">{num(m.end_value)}</td><td className="num">{share(m.total_return)}</td>
              <td className="num">{share(m.cagr)}</td><td className="num">{m.max_drawdown === null ? "–" : "−" + pct(m.max_drawdown)}</td></tr>
          ))}
        </tbody>
      </table></div>
      <LineChart series={series} showLegend />
      <p className="muted hint">
        {r.trades} trades over {r.days} {r.timeframe === "1h" ? "hours" : "trading days"}{r.exit_sales ? `, ${r.exit_sales} of them sales by the profit, loss or time rules` : ""}.
        {" "}Its value changed on {pct(r.days_invested_pct)} of {r.timeframe === "1h" ? "hours" : "days"}; the rest of the time it was entirely in cash.
        {" "}Costs assumed: {num(r.fee_bps / 100, 2)}% fee and {num(r.slippage_bps / 100, 2)}% worse price on every trade.
        {r.refused ? ` ${r.refused} orders were refused by the risk limits.` : ""}
      </p>
      <p className="muted hint">
        Past prices are not a forecast. Settings tuned until the past looks good usually disappoint afterwards, and the loss limits that would pause a live strategy are not simulated here.
      </p>
    </div>
  );
}

/** Why a strategy does what it does: the rule, each setting, and its latest decision symbol by symbol. */
function Explanation({ i, connection, spec, decision }: { i: Instance; connection: Connection; spec?: Catalogue["strategies"][number]; decision?: Decision | null }) {
  if (!spec) return null;
  const symbols = decision ? Object.keys(decision.target_weights).sort() : [];
  return (
    <details className="explain">
      <summary>How it works, and why it holds what it holds</summary>
      <h3>The rule</h3>
      {spec.how.map((text, n) => <p key={n}>{text}</p>)}
      <h3>Its settings</h3>
      <dl>
        {i.timeframe === "1h" && (
          <div><dt>How often it trades: every hour</dt>
            <dd>It decides a couple of minutes after each hour, on hourly prices, instead of once a day. Every length in its settings counts hours, so where the texts here say days, read hours.</dd></div>
        )}
        {Object.entries(spec.params).map(([k, r]) => (
          <div key={k}><dt>{i.timeframe === "1h" ? r.label.replace("(days)", "(hours)") : r.label}: {i.params[k] ?? r.default}</dt><dd>{r.help}</dd></div>
        ))}
        <div><dt>Share of the budget: {pct(i.allocation_pct)}</dt>
          <dd>How much of this connection's budget ({num(connection.budget)} {connection.currency}) the strategy may use: {num(connection.budget * i.allocation_pct)} {connection.currency}. It never touches the rest. Lower it to keep money out of trading or to make room for another strategy; the strategy sells down to fit at its next rebalance.</dd></div>
        <div><dt>Symbols: {i.symbols.join(", ")}</dt>
          <dd>The only things it may buy. The list is yours to choose: any symbol this exchange trades can go on it. Each symbol gets an equal part ({pct(1 / Math.max(1, i.symbols.length))} with {i.symbols.length}), so a longer list spreads the money thinner.</dd></div>
        <div><dt>Taking profit and cutting losses{Object.keys(i.exits).length ? "" : ": off"}</dt>
          <dd>{Object.keys(i.exits).length === 0
            ? "A holding is sold only when the strategy's own rule says so. Edit can add a profit target, a stop-loss or a longest holding time."
            : [
              i.exits.take_profit_pct && `A holding is sold once it closes ${pct(i.exits.take_profit_pct)} above what it cost.`,
              i.exits.stop_loss_pct && `It is sold once it closes ${pct(i.exits.stop_loss_pct)} below what it cost.`,
              i.exits.max_hold_days && `It is sold after ${i.exits.max_hold_days} days whatever it has done.`,
              `After such a sale the symbol is ${i.exits.rebuy_wait_days ? `left alone for ${i.exits.rebuy_wait_days} days` : "free to be bought again at the next daily check"}.`,
              "These are checked once a day against the latest close, so a sale can be at a different price than the target.",
            ].filter(Boolean).join(" ")}</dd></div>
        <div><dt>Risk limits</dt>
          <dd>At most {pct(i.max_position_pct)} in one symbol and {pct(i.max_gross_exposure_pct)} invested in total. It pauses itself after losing {pct(i.max_daily_loss_pct)} in a day or falling {pct(i.max_drawdown_pct)} from its peak, and places at most {i.max_orders_per_day} orders a day.</dd></div>
      </dl>
      <p className="muted">All of these can be changed with Edit. {spec.notes.join(" ")}</p>
      <h3>Its latest decision</h3>
      {!decision
        ? <p className="muted">It has not decided anything yet. Each symbol's reason appears here after its first rebalance under this version.</p>
        : (
          <>
            <p className="muted">Decided {when(decision.ts)} using prices up to the close of {decision.last_bar}. It placed {decision.orders.length} order{decision.orders.length === 1 ? "" : "s"}{decision.rejected.length ? ` and ${decision.rejected.length} were refused` : ""}.</p>
            <div className="scroll"><table>
              <thead><tr><th>Symbol</th><th className="num">Wanted share</th><th>Why</th></tr></thead>
              <tbody>
                {symbols.map((s) => (
                  <tr key={s}><td>{s}</td><td className="num">{pct(decision.target_weights[s])}</td>
                    <td className="wrap">{decision.reasons[s] ?? <span className="muted">not recorded for this decision</span>}</td></tr>
                ))}
                {decision.rejected.map((r, n) => (
                  <tr key={`r${n}`}><td>{r.symbol}</td><td className="num">–</td><td className="wrap">Order to {r.side} {num(r.qty, 4)} refused: {r.reason}</td></tr>
                ))}
              </tbody>
            </table></div>
          </>
        )}
    </details>
  );
}

export function Strategies({ connection, fail, picker }: { connection: Connection; fail: Fail; picker: ReactNode }) {
  const [rows, setRows] = useState<Instance[] | null>(null);
  const [catalogue, setCatalogue] = useState<Catalogue | null>(null);
  const [exchanges, setExchanges] = useState<Exchange[]>([]);
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [decisions, setDecisions] = useState<Record<number, Decision | null>>({});
  const load = useCallback(() => {
    api<Instance[]>(`connections/${connection.id}/instances`).then(setRows).catch(fail);
    api<Summary>(`connections/${connection.id}/summary`)
      .then((s) => setDecisions(Object.fromEntries(s.instances.map((x) => [x.id, x.last_decision])))).catch(fail);
  }, [connection.id, fail]);
  useEffect(load, [load]);
  useEffect(() => {
    api<Catalogue>("strategies").then(setCatalogue).catch(fail);
    api<Exchange[]>("exchanges").then(setExchanges).catch(fail);
  }, [fail]);
  const act = useAction(fail, load);
  if (!rows || !catalogue) return <p className="muted">Loading…</p>;

  const used = rows.reduce((a, i) => a + i.allocation_pct, 0);
  const exchange = exchanges.find((x) => x.id === connection.exchange);
  const label = (id: string) => catalogue.strategies.find((s) => s.id === id)?.label ?? id;
  const done = () => { setEditing(null); load(); };
  const doInst = (i: Instance, action: string, confirmText?: string) => act.run(() => api(`instances/${i.id}/actions/${action}`, "POST"), confirmText);

  return (
    <>
      <header>
        <h1>Strategies on {connection.label}</h1>
        {picker}
        <button className="primary" disabled={editing === "new" || used >= 1} onClick={() => setEditing("new")}>Add strategy</button>
      </header>
      <p className="muted" style={{ margin: 0 }}>Budget {num(connection.budget)} {connection.currency} · {pct(used)} given to strategies · {pct(Math.max(0, 1 - used))} free.
        {connection.budget === 0 && " The budget is 0, so strategies have nothing to trade with: set it under Connections."}</p>
      {act.error && <div className="notice">{act.error}</div>}

      {editing === "new" && (
        <section className="card">
          <h2>New strategy</h2>
          <StrategyForm connection={connection} catalogue={catalogue} exchange={exchange} free={Math.max(0, 1 - used)} fail={fail} onDone={done} onCancel={() => setEditing(null)} />
        </section>
      )}

      {rows.map((i) => (
        <section className="card" key={i.id}>
          <div className="row">
            <h2 style={{ margin: 0, marginRight: "auto" }}>{i.name}</h2>
            <Badge state={instanceState(i)} />
          </div>
          <p>{label(i.strategy)}{(Object.keys(i.params).length ? ` (${Object.entries(i.params).map(([k, v]) => `${catalogue.strategies.find((s) => s.id === i.strategy)?.params[k]?.label ?? k}: ${v}`).join(", ")})` : "").replace(/\(days\)/g, i.timeframe === "1h" ? "(hours)" : "(days)")}{i.timeframe === "1h" ? " · every hour" : ""} · {pct(i.allocation_pct)} of the budget ({num(connection.budget * i.allocation_pct)} {connection.currency}) · {i.symbols.join(", ")}</p>
          {i.paused && i.pause_reason && <div className="notice">Paused: {i.pause_reason}</div>}
          {editing !== i.id && <Explanation i={i} connection={connection} spec={catalogue.strategies.find((s) => s.id === i.strategy)} decision={decisions[i.id]} />}
          {editing === i.id
            ? <StrategyForm connection={connection} existing={i} catalogue={catalogue} exchange={exchange} free={Math.max(0, 1 - used + i.allocation_pct)} fail={fail} onDone={done} onCancel={() => setEditing(null)} />
            : (
              <div className="row">
                <button onClick={() => setEditing(i.id)}>Edit</button>
                {i.enabled && (i.paused
                  ? <button disabled={act.busy} onClick={() => doInst(i, "resume")}>Resume</button>
                  : <button disabled={act.busy} onClick={() => doInst(i, "pause")}>Pause</button>)}
                {i.enabled && !i.wind_down && <button disabled={act.busy} onClick={() => doInst(i, "disable", "Stop this strategy? It keeps what it holds and places no more orders.")}>Stop</button>}
                {(!i.enabled || i.wind_down) && <button disabled={act.busy} onClick={() => doInst(i, "enable")}>{i.wind_down ? "Cancel wind down" : "Start"}</button>}
                {!i.wind_down && <button disabled={act.busy} onClick={() => doInst(i, "wind-down", "Sell everything this strategy holds at its next rebalance, then stop it?")}>Wind down</button>}
                <button className="danger" disabled={act.busy} onClick={() => doInst(i, "remove", "Remove this strategy? Its past orders stay in the log.")}>Remove</button>
              </div>
            )}
        </section>
      ))}
      {rows.length === 0 && editing !== "new" && <section className="card"><p className="muted" style={{ margin: 0 }}>No strategies yet. Nothing is traded until a strategy is given a share of the budget.</p></section>}
    </>
  );
}

// -------------------------------------------------------------- connections
function ConnectionCard({ c, exchange, fail, reload }: { c: Connection; exchange?: Exchange; fail: Fail; reload: () => void }) {
  const [label, setLabel] = useState(c.label); const [budget, setBudget] = useState(String(c.budget));
  const [keys, setKeys] = useState(false); const [creds, setCreds] = useState<Record<string, string>>({});
  const [note, setNote] = useState("");
  const act = useAction(fail, reload);
  const save = async () => { if (await act.run(() => api(`connections/${c.id}`, "PATCH", { label, budget: Number(budget) }))) setNote("Saved."); };
  const verify = async () => {
    setNote("");
    await act.run(async () => {
      const r = await api<Connection>(`connections/${c.id}/actions/verify`, "POST");
      setNote(r.status === "ok" ? "The exchange accepted the keys." : r.status_detail);
    });
  };
  const replace = async () => {
    if (await act.run(() => api(`connections/${c.id}/credentials`, "POST", { credentials: creds }))) { setKeys(false); setCreds({}); setNote("Keys replaced."); }
  };
  const changed = label !== c.label || Number(budget) !== c.budget;
  return (
    <section className="card narrow">
      <div className="row"><h2 style={{ margin: 0, marginRight: "auto" }}>{c.label}</h2><Badge state={connectionState(c)} /></div>
      <p>{exchange?.name ?? c.exchange}{exchange?.always_open ? " · trades every day" : ""} · key ending {c.key_hint.replace("…", "")}{c.last_checked_at ? ` · keys last checked ${when(c.last_checked_at)}` : ""}</p>
      <form className="stack" onSubmit={(e) => { e.preventDefault(); save(); }}>
        <div className="grid2">
          <TextField id={`c${c.id}-label`} label="Name" value={label} onChange={(v) => { setLabel(v); setNote(""); }} />
          <TextField id={`c${c.id}-budget`} label={`Budget (${c.currency})`} value={budget} onChange={(v) => { setBudget(v); setNote(""); }}
            hint="Strategies resize to fit at their next rebalance." />
        </div>
        {keys && exchange && (
          <div className="grid2">
            {exchange.fields.map((f) => (
              <TextField key={f.name} id={`c${c.id}-${f.name}`} label={`New ${f.label}`} type={f.secret ? "password" : "text"}
                value={creds[f.name] ?? ""} onChange={(v) => setCreds({ ...creds, [f.name]: v })} />
            ))}
          </div>
        )}
        {act.error && <div className="notice">{act.error}</div>}
        {note && !act.error && <div className="notice">{note}</div>}
        <div className="row">
          <button className="primary" disabled={!changed || act.busy || !(Number(budget) >= 0)}>Save</button>
          <button type="button" disabled={act.busy} onClick={verify}>Check keys</button>
          {keys
            ? <><button type="button" disabled={act.busy || !exchange?.fields.every((f) => (creds[f.name] ?? "").trim())} onClick={replace}>Check and save new keys</button>
              <button type="button" onClick={() => { setKeys(false); setCreds({}); }}>Cancel</button></>
            : <button type="button" onClick={() => setKeys(true)}>Replace keys</button>}
          <button type="button" className="danger" disabled={act.busy}
            onClick={() => act.run(() => api(`connections/${c.id}/actions/remove`, "POST"), "Remove this connection and its strategies? Its stored keys are no longer used. Past orders stay in the log.")}>Remove</button>
        </div>
      </form>
    </section>
  );
}

export function Connections({ list, reload, fail }: { list: Connection[]; reload: () => void; fail: Fail }) {
  const [exchanges, setExchanges] = useState<Exchange[]>([]);
  const [adding, setAdding] = useState(false);
  useEffect(() => { api<Exchange[]>("exchanges").then(setExchanges).catch(fail); }, [fail]);
  return (
    <>
      <header>
        <h1>Exchange connections</h1>
        <button className="primary" disabled={adding} onClick={() => setAdding(true)}>Add connection</button>
      </header>
      {adding && <ConnectForm title="Connect another account" fail={fail} onDone={() => { setAdding(false); reload(); }}
        intro={<p className="muted">Each connection needs its own exchange account: one account cannot be connected twice. <button type="button" onClick={() => setAdding(false)}>Cancel</button></p>} />}
      {list.map((c) => <ConnectionCard key={`${c.id}-${c.label}-${c.budget}`} c={c} exchange={exchanges.find((x) => x.id === c.exchange)} fail={fail} reload={reload} />)}
    </>
  );
}
