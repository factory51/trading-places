import { Fragment, useCallback, useEffect, useState } from "react";
import { Connection, User, api, num, pct, when } from "./api";

type Fail = (e: unknown) => void;
type Detail = Record<string, any>;
type Audit = {
  id: number; ts: string; user_id: number | null; category: string; action: string; subject: string; detail: Detail; ip: string;
  user: string; actor: string; connection: string; strategy: string;
};
const CATEGORIES: [string, string][] = [
  ["auth", "Sign-ins and accounts"], ["config", "Settings changes"], ["decision", "Trading decisions"], ["order", "Orders and fills"],
  ["risk", "Pauses and kill switches"], ["broker", "Calls to the exchange"], ["system", "System"],
];
const PERIODS: [string, string][] = [["0", "Today"], ["6", "Last 7 days"], ["29", "Last 30 days"], ["", "All time"]];
const PAGE = 100;
const day = (offset: number) => new Date(Date.now() - offset * 86400000).toISOString().slice(0, 10);

/** One readable line for the rows people look at most; the full detail is a click away. */
function describe(r: Audit): string {
  const d = r.detail;
  const key = `${r.category}/${r.action}`;
  if (key === "decision/rebalance") {
    const orders = (d.orders ?? []).map((o: Detail) => `${o.side} ${num(o.qty, 4)} ${o.symbol}`).join(", ");
    return `${d.orders?.length ?? 0} order${d.orders?.length === 1 ? "" : "s"}${orders ? ` (${orders})` : ""}, ${d.rejected?.length ?? 0} refused · slice worth ${num(d.slice_equity)}`;
  }
  if (key === "order/filled") return `${d.side} ${num(d.qty, 4)} at ${num(d.price)}`;
  if (key === "order/submitted") return `${d.side} ${num(d.qty, 4)}`;
  if (key === "order/status_changed") return `${d.from} → ${d.to}`;
  if (key === "broker/calls_summary") return `${d.total} routine calls in ${d.minutes} min, ${d.failed} failed${d.last_error ? ` · ${d.last_error}` : ""}`;
  if (r.category === "broker") return `${d.outcome === "ok" ? "ok" : "failed"} in ${num(d.ms, 0)} ms${d.side ? ` · ${d.side} ${num(d.qty, 4)}` : ""}${d.error ? ` · ${d.error}` : ""}`;
  if (key === "system/back_online") return `after ${d.minutes_offline} min offline`;
  if (d.reason) return String(d.reason);
  if (d.error) return String(d.error);
  const parts = Object.entries(d).filter(([, v]) => v === null || typeof v !== "object" || Array.isArray(v))
    .map(([k, v]) => `${k.replace(/_/g, " ")}: ${Array.isArray(v) ? v.join(" → ") : v}`);
  const text = parts.join(" · ");
  return text.length > 110 ? text.slice(0, 107) + "…" : text;
}

export function ActivityLog({ user, fail }: { user: User; fail: Fail }) {
  const admin = user.role === "admin";
  const [rows, setRows] = useState<Audit[]>([]);
  const [more, setMore] = useState(false);
  const [open, setOpen] = useState<number | null>(null);
  const [category, setCategory] = useState(""); const [period, setPeriod] = useState("6");
  const [whose, setWhose] = useState("mine"); const [connection, setConnection] = useState("");
  const [search, setSearch] = useState(""); const [typed, setTyped] = useState("");
  const [connections, setConnections] = useState<Connection[]>([]);
  const [users, setUsers] = useState<User[]>([]);

  useEffect(() => {
    api<Connection[]>("connections").then(setConnections).catch(fail);
    if (admin) api<User[]>("admin/users").then(setUsers).catch(fail);
  }, [admin, fail]);
  useEffect(() => { const id = setTimeout(() => setSearch(typed), 300); return () => clearTimeout(id); }, [typed]);

  const params = useCallback(() => {
    const q = new URLSearchParams();
    if (category) q.set("category", category);
    if (period) q.set("since", day(Number(period)));
    if (whose === "everyone") q.set("everyone", "true"); else if (whose !== "mine") q.set("user_id", whose);
    if (connection && whose === "mine") q.set("connection_id", connection);
    if (search.trim()) q.set("q", search.trim());
    return q;
  }, [category, period, whose, connection, search]);

  const load = useCallback(async (before?: number) => {
    const q = params();
    q.set("limit", String(PAGE));
    if (before) q.set("before", String(before));
    try {
      const page = await api<Audit[]>(`audit?${q}`);
      setRows((old) => (before ? [...old, ...page] : page));
      setMore(page.length === PAGE);
    } catch (e) { fail(e); }
  }, [params, fail]);
  useEffect(() => { setOpen(null); load(); }, [load]);

  const others = whose !== "mine";
  const columns = 5 + (others ? 1 : 0);
  return (
    <section className="card">
      <h2>Activity log</h2>
      <div className="filters">
        <label className="muted">Show{" "}
          <select value={category} onChange={(e) => setCategory(e.target.value)}>
            <option value="">Everything</option>
            {CATEGORIES.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
          </select>
        </label>
        <label className="muted">Period{" "}
          <select value={period} onChange={(e) => setPeriod(e.target.value)}>
            {PERIODS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
          </select>
        </label>
        {admin && (
          <label className="muted">Whose{" "}
            <select value={whose} onChange={(e) => setWhose(e.target.value)}>
              <option value="mine">Mine</option>
              <option value="everyone">Everyone and the system</option>
              {users.filter((u) => u.id !== user.id).map((u) => <option key={u.id} value={u.id}>{u.email}</option>)}
            </select>
          </label>
        )}
        {!others && connections.length > 1 && (
          <label className="muted">Connection{" "}
            <select value={connection} onChange={(e) => setConnection(e.target.value)}>
              <option value="">All</option>
              {connections.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
            </select>
          </label>
        )}
        <input type="search" placeholder="Search action or subject" aria-label="Search action or subject" value={typed} onChange={(e) => setTyped(e.target.value)} />
        <a className="button" href={`/api/audit.csv?${params()}`} download>Export CSV</a>
      </div>
      <div className="scroll"><table className="log">
        <thead><tr><th>Time</th><th>What</th><th>About</th>{others && <th>User</th>}<th>Detail</th><th /></tr></thead>
        <tbody>
          {rows.map((r) => (
            <Fragment key={r.id}>
              <tr className={`selectable ${open === r.id ? "selected" : ""}`} onClick={() => setOpen(open === r.id ? null : r.id)}>
                <td>{when(r.ts)}</td>
                <td>{r.action.replace(/_/g, " ")}<span className="muted"> · {r.category}</span></td>
                <td>{[r.strategy || r.connection, r.subject && r.subject !== r.strategy && r.subject !== r.connection ? r.subject : ""].filter(Boolean).join(" · ")}</td>
                {others && <td>{r.user || (r.user_id === null ? "system" : r.user_id)}</td>}
                <td className="muted wrap">{describe(r)}</td>
                <td className="muted">{open === r.id ? "▾" : "▸"}</td>
              </tr>
              {open === r.id && (
                <tr><td colSpan={columns + 1} className="wrap">
                  <div className="muted hint">
                    #{r.id} · {new Date(r.ts).toISOString()}{r.actor && r.actor !== r.user ? ` · done by ${r.actor}` : ""}{r.connection ? ` · ${r.connection}` : ""}{r.ip ? ` · from ${r.ip}` : ""}
                  </div>
                  <pre>{Object.keys(r.detail).length ? JSON.stringify(r.detail, null, 2) : "No further detail."}</pre>
                </td></tr>
              )}
            </Fragment>
          ))}
          {rows.length === 0 && <tr><td colSpan={columns + 1} className="muted">Nothing logged for these filters.</td></tr>}
        </tbody>
      </table></div>
      <div className="row" style={{ marginTop: 12 }}>
        {more && <button onClick={() => load(rows[rows.length - 1].id)}>Show older</button>}
        <span className="muted hint">{rows.length} shown. The export contains everything that matches the filters. Entries cannot be edited or deleted.</span>
      </div>
    </section>
  );
}

// ------------------------------------------------------------ admin overview
type Overview = {
  system: { global_kill: boolean; env_kill: boolean; mode: string; runner_last_seen: string | null; runner_started: string | null; problems_24h: number };
  users: {
    id: number; email: string; role: string; status: string; last_login: string | null;
    connections: {
      id: number; label: string; currency: string; budget: number; status: string; paused: boolean; pause_reason: string; killed: boolean;
      account_value: number | null; last_seen: string | null; problems_24h: number;
      strategies: { id: number; name: string; allocation_pct: number; enabled: boolean; wind_down: boolean; paused: boolean; pause_reason: string; last_run: { date: string; status: string } | null }[];
    }[];
  }[];
};

export function AdminOverview({ fail }: { fail: Fail }) {
  const [data, setData] = useState<Overview | null>(null);
  const load = useCallback(() => { api<Overview>("admin/overview").then(setData).catch(fail); }, [fail]);
  useEffect(() => { load(); const id = setInterval(load, 30000); return () => clearInterval(id); }, [load]);
  if (!data) return null;
  const s = data.system;
  const stale = !s.runner_last_seen || Date.now() - Date.parse(s.runner_last_seen) > 20 * 60000;
  const connections = data.users.flatMap((u) => u.connections.map((c) => ({ ...c, owner: u.email, disabled: u.status !== "active" })));
  const state = (c: (typeof connections)[number]) =>
    c.disabled ? "User disabled" : c.killed || s.global_kill || s.env_kill ? "Kill switch on" : c.paused ? `Paused: ${c.pause_reason}` : c.status !== "ok" ? "Keys not accepted" : "Running";
  return (
    <>
      <section className="tiles">
        <div className="card tile"><div className="label">Runner</div>
          <div className="value small">{connections.length === 0 ? "Nothing to run yet" : stale ? "Not seen recently" : "Running"}</div>
          <div className="sub">{s.runner_last_seen ? `last recorded ${when(s.runner_last_seen)}` : "no account recorded yet"}{s.runner_started ? ` · started ${when(s.runner_started)}` : ""}</div></div>
        <div className="card tile"><div className="label">Users</div>
          <div className="value">{data.users.filter((u) => u.status === "active").length}</div><div className="sub">{data.users.length} in total</div></div>
        <div className="card tile"><div className="label">Connections</div>
          <div className="value">{connections.length}</div><div className="sub">{connections.reduce((a, c) => a + c.strategies.length, 0)} strategies</div></div>
        <div className="card tile"><div className="label">Problems in the last 24 hours</div>
          <div className="value">{s.problems_24h}</div><div className="sub">errors, outages, automatic pauses</div></div>
      </section>
      <section className="card">
        <h2>Everyone's connections</h2>
        <div className="scroll"><table>
          <thead><tr><th>User</th><th>Connection</th><th>State</th><th className="num">Budget</th><th className="num">Account value</th>
            <th>Strategies</th><th>Last recorded</th><th className="num">Problems (24h)</th></tr></thead>
          <tbody>
            {connections.map((c) => (
              <tr key={c.id}>
                <td>{c.owner}</td><td>{c.label}</td><td>{state(c)}</td>
                <td className="num">{num(c.budget)} {c.currency}</td><td className="num">{num(c.account_value)}</td>
                <td className="wrap">{c.strategies.map((i) => `${i.name} ${pct(i.allocation_pct)}${i.paused ? " (paused)" : !i.enabled ? " (stopped)" : i.wind_down ? " (winding down)" : ""}`).join(", ") || <span className="muted">none</span>}</td>
                <td>{c.last_seen ? when(c.last_seen) : "never"}</td><td className="num">{c.problems_24h}</td>
              </tr>
            ))}
            {connections.length === 0 && <tr><td colSpan={8} className="muted">Nobody has connected an exchange account yet.</td></tr>}
          </tbody>
        </table></div>
        <p className="muted hint" style={{ margin: "10px 0 0" }}>Read-only. Keys are never shown, and only the owner can change a connection. Details are in the Activity log under "Everyone and the system".</p>
      </section>
    </>
  );
}
