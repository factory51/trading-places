import { FormEvent, ReactNode, useCallback, useEffect, useState } from "react";
import { Unauthorized, User, api, message, when } from "./api";
import { ConnectForm, ConnectionPicker, Connections, LegacyImport, Strategies, TradingDashboard, useConnections } from "./Trading";
import { ActivityLog, AdminOverview } from "./Activity";
import Dashboard from "./Dashboard";

const MIN_PASSWORD = 10;

function Card({ title, children, onSubmit }: { title: string; children: ReactNode; onSubmit: (e: FormEvent) => void }) {
  return (
    <form className="login card" onSubmit={(e) => { e.preventDefault(); onSubmit(e); }}>
      <h1 style={{ margin: 0, fontSize: 18 }}>{title}</h1>
      {children}
    </form>
  );
}

function Field(p: { id: string; label: string; type?: string; value: string; onChange: (v: string) => void; autoComplete?: string; autoFocus?: boolean; hint?: string }) {
  return (
    <div className="field">
      <label htmlFor={p.id}>{p.label}</label>
      <input id={p.id} type={p.type ?? "text"} value={p.value} autoComplete={p.autoComplete} autoFocus={p.autoFocus}
        onChange={(e) => p.onChange(e.target.value)} />
      {p.hint && <span className="muted hint">{p.hint}</span>}
    </div>
  );
}

function Setup({ onDone }: { onDone: (u: User) => void }) {
  const [key, setKey] = useState(""); const [email, setEmail] = useState(""); const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const submit = async () => {
    try { onDone(await api<User>("setup", "POST", { setup_key: key, email, password })); } catch (e) { setError(message(e)); }
  };
  return (
    <Card title="Set up Autotrader" onSubmit={submit}>
      <p className="muted" style={{ margin: 0 }}>Create the administrator account. This page works once, and only with the setup key from the install.</p>
      <Field id="key" label="Setup key" type="password" value={key} onChange={setKey} autoFocus hint="SETUP_KEY in the .env file" />
      <Field id="email" label="Your email" type="email" value={email} onChange={setEmail} autoComplete="username" />
      <Field id="password" label="Choose a password" type="password" value={password} onChange={setPassword} autoComplete="new-password" hint={`At least ${MIN_PASSWORD} characters`} />
      {error && <div className="notice">{error}</div>}
      <button className="primary" disabled={!key || !email || password.length < MIN_PASSWORD}>Create admin account</button>
    </Card>
  );
}

function Login({ onDone }: { onDone: (u: User) => void }) {
  const [email, setEmail] = useState(""); const [password, setPassword] = useState(""); const [error, setError] = useState("");
  const submit = async () => {
    try { onDone(await api<User>("auth/login", "POST", { email, password })); } catch (e) { setError(message(e)); }
  };
  return (
    <Card title="Sign in to Autotrader" onSubmit={submit}>
      <Field id="email" label="Email" type="email" value={email} onChange={setEmail} autoComplete="username" autoFocus />
      <Field id="password" label="Password" type="password" value={password} onChange={setPassword} autoComplete="current-password" />
      {error && <div className="notice">{error}</div>}
      <button className="primary" disabled={!email || !password}>Sign in</button>
    </Card>
  );
}

function AcceptInvite({ token, onDone }: { token: string; onDone: (u: User) => void }) {
  const [email, setEmail] = useState<string | null>(null); const [password, setPassword] = useState(""); const [error, setError] = useState("");
  const [dead, setDead] = useState(false);
  useEffect(() => {
    api<{ email: string }>(`invites/${encodeURIComponent(token)}`).then((r) => setEmail(r.email)).catch(() => setDead(true));
  }, [token]);
  const submit = async () => {
    try {
      const u = await api<User>(`invites/${encodeURIComponent(token)}/accept`, "POST", { password });
      window.history.replaceState(null, "", "/");
      onDone(u);
    } catch (e) { setError(message(e)); }
  };
  if (dead) return <div className="login card"><h1 style={{ margin: 0, fontSize: 18 }}>Invite not valid</h1><p className="muted">This invite link has been used, revoked or has expired. Ask the administrator for a new one.</p><a href="/">Go to sign in</a></div>;
  if (email === null) return <main><p className="muted">Loading…</p></main>;
  return (
    <Card title="Create your account" onSubmit={submit}>
      <p className="muted" style={{ margin: 0 }}>You were invited as <b>{email}</b>.</p>
      <Field id="password" label="Choose a password" type="password" value={password} onChange={setPassword} autoComplete="new-password" autoFocus hint={`At least ${MIN_PASSWORD} characters`} />
      {error && <div className="notice">{error}</div>}
      <button className="primary" disabled={password.length < MIN_PASSWORD}>Create account</button>
    </Card>
  );
}

type Invite = { id: number; email: string; state: string; created_at: string; expires_at: string; path?: string };

function Admin({ me, fail }: { me: User; fail: (e: unknown) => void }) {
  const [users, setUsers] = useState<User[]>([]); const [invites, setInvites] = useState<Invite[]>([]);
  const [email, setEmail] = useState(""); const [link, setLink] = useState(""); const [error, setError] = useState("");
  const load = useCallback(() => {
    Promise.all([api<User[]>("admin/users"), api<Invite[]>("admin/invites")]).then(([u, i]) => { setUsers(u); setInvites(i); }).catch(fail);
  }, [fail]);
  useEffect(load, [load]);
  const invite = async () => {
    setError(""); setLink("");
    try {
      const inv = await api<Invite>("admin/invites", "POST", { email });
      setLink(window.location.origin + inv.path); setEmail(""); load();
    } catch (e) { if (e instanceof Unauthorized) fail(e); else setError(message(e)); }
  };
  const post = (path: string) => api(path, "POST").then(load).catch((e) => (e instanceof Unauthorized ? fail(e) : setError(message(e))));
  return (
    <>
      <section className="card">
        <h2>Invite a user</h2>
        <form className="filters" onSubmit={(e) => { e.preventDefault(); invite(); }}>
          <input type="email" placeholder="their email address" aria-label="Email to invite" value={email} onChange={(e) => setEmail(e.target.value)} style={{ minWidth: 260 }} />
          <button className="primary" disabled={!email}>Create invite link</button>
        </form>
        {error && <div className="notice">{error}</div>}
        {link && (
          <div className="notice">
            Send this link to them yourself. It works once, and is shown only now:
            <div className="filters" style={{ marginTop: 6 }}><code className="link">{link}</code>
              <button type="button" onClick={() => navigator.clipboard?.writeText(link)}>Copy</button></div>
          </div>
        )}
      </section>
      <section className="cols">
        <div className="card">
          <h2>Users</h2>
          <div className="scroll"><table>
            <thead><tr><th>Email</th><th>Role</th><th>Status</th><th>Since</th><th /></tr></thead>
            <tbody>{users.map((u) => (
              <tr key={u.id}><td>{u.email}</td><td>{u.role}</td><td>{u.status}</td><td>{when(u.created_at)}</td>
                <td className="num">{u.id !== me.id && (u.status === "active"
                  ? <button onClick={() => window.confirm(`Disable ${u.email}? They are signed out at once.`) && post(`admin/users/${u.id}/disable`)}>Disable</button>
                  : <button onClick={() => post(`admin/users/${u.id}/enable`)}>Enable</button>)}</td></tr>
            ))}</tbody>
          </table></div>
        </div>
        <div className="card">
          <h2>Invites</h2>
          <div className="scroll"><table>
            <thead><tr><th>Email</th><th>State</th><th>Expires</th><th /></tr></thead>
            <tbody>
              {invites.map((i) => (
                <tr key={i.id}><td>{i.email}</td><td>{i.state}</td><td>{when(i.expires_at)}</td>
                  <td className="num">{i.state === "open" && <button onClick={() => post(`admin/invites/${i.id}/revoke`)}>Revoke</button>}</td></tr>
              ))}
              {invites.length === 0 && <tr><td colSpan={4} className="muted">No invites yet.</td></tr>}
            </tbody>
          </table></div>
        </div>
      </section>
    </>
  );
}

function Account({ user, fail }: { user: User; fail: (e: unknown) => void }) {
  const [current, setCurrent] = useState(""); const [next, setNext] = useState(""); const [note, setNote] = useState("");
  const submit = async () => {
    try {
      await api("auth/password", "POST", { current, new: next });
      setCurrent(""); setNext(""); setNote("Password changed. Other browsers have been signed out.");
    } catch (e) { if (e instanceof Unauthorized) fail(e); else setNote(message(e)); }
  };
  return (
    <section className="card" style={{ maxWidth: 420 }}>
      <h2>Account</h2>
      <p>{user.email} · {user.role}</p>
      <form className="stack" onSubmit={(e) => { e.preventDefault(); submit(); }}>
        <Field id="current" label="Current password" type="password" value={current} onChange={setCurrent} autoComplete="current-password" />
        <Field id="new" label="New password" type="password" value={next} onChange={setNext} autoComplete="new-password" hint={`At least ${MIN_PASSWORD} characters`} />
        {note && <div className="notice">{note}</div>}
        <button className="primary" disabled={!current || next.length < MIN_PASSWORD}>Change password</button>
      </form>
    </section>
  );
}

type Page = "dashboard" | "strategies" | "connections" | "activity" | "admin" | "history" | "account";

function Onboarding({ user, fail, onDone }: { user: User; fail: (e: unknown) => void; onDone: () => void }) {
  return (
    <>
      {user.role === "admin" && <LegacyImport fail={fail} onDone={onDone} />}
      <ConnectForm title="Connect your paper trading account" fail={fail} onDone={onDone}
        intro={<p className="muted">Before anything else, connect your own paper trading account. It uses pretend money, so nothing here can cost you anything. Your keys are checked, then stored encrypted and never shown again.</p>} />
    </>
  );
}

/** The pages that need the user's connections: dashboard, strategies, connections. */
function Trading({ page, fail, onNone }: { page: Page; fail: (e: unknown) => void; onNone: () => void }) {
  const { list, load } = useConnections(fail);
  const [chosen, setChosen] = useState<number | null>(null);
  useEffect(() => { if (list && list.length === 0) onNone(); }, [list, onNone]);
  if (!list || list.length === 0) return <p className="muted">Loading…</p>;
  const current = list.find((c) => c.id === chosen) ?? list[0];
  const picker = <ConnectionPicker list={list} value={current.id} onChange={setChosen} />;
  if (page === "strategies") return <Strategies key={current.id} connection={current} fail={fail} picker={picker} />;
  if (page === "connections") return <Connections list={list} reload={load} fail={fail} />;
  return <TradingDashboard key={current.id} connectionId={current.id} fail={fail} picker={picker} />;
}

function KillAll({ fail }: { fail: (e: unknown) => void }) {
  const [state, setState] = useState<{ global_kill: boolean; env_kill: boolean } | null>(null);
  const load = useCallback(() => { api<{ global_kill: boolean; env_kill: boolean }>("admin/system").then(setState).catch(fail); }, [fail]);
  useEffect(load, [load]);
  if (!state) return null;
  const set = (on: boolean) => {
    if (!window.confirm(on ? "Cancel every open order for every user and stop all trading?" : "Allow trading again for everyone? Connections that were killed one by one stay killed.")) return;
    api(`admin/kill-all/${on ? "on" : "off"}`, "POST").then(load).catch(fail);
  };
  return (
    <section className="card">
      <h2>Stop everything</h2>
      <p>{state.global_kill ? "The kill switch for all users is ON: nothing is being traded." : "Trading is allowed. The kill switch cancels every user's open orders and stops all strategies; it does not sell anything."}
        {state.env_kill && " KILL_SWITCH is also set in the settings file, which stops trading regardless of this switch."}</p>
      {state.global_kill
        ? <button onClick={() => set(false)}>Allow trading again</button>
        : <button className="danger" onClick={() => set(true)}>Kill switch for all users</button>}
    </section>
  );
}

const TRADING: Page[] = ["dashboard", "strategies", "connections"];

export default function App() {
  const [boot, setBoot] = useState<"loading" | "setup" | "anon" | "in">("loading");
  const [user, setUser] = useState<User | null>(null);
  const [page, setPage] = useState<Page>("dashboard");
  const [error, setError] = useState("");
  const inviteToken = window.location.pathname.startsWith("/invite/") ? window.location.pathname.slice("/invite/".length) : "";

  const signedIn = async (u: User) => {
    // Sign-in answers do not say whether an exchange is connected yet; /auth/me does.
    const me = await api<User>("auth/me").catch(() => u);
    setUser(me); setBoot("in"); setPage("dashboard");
  };
  const signedOut = useCallback(() => { setUser(null); setBoot("anon"); }, []);
  const notOnboarded = useCallback(() => setUser((u) => (u ? { ...u, onboarded: false } : u)), []);
  const fail = useCallback((e: unknown) => { if (e instanceof Unauthorized) signedOut(); else setError(message(e)); }, [signedOut]);

  useEffect(() => {
    (async () => {
      try {
        const { needs_setup } = await api<{ needs_setup: boolean }>("setup");
        if (needs_setup) return setBoot("setup");
        try { const me = await api<User>("auth/me"); setUser(me); setBoot("in"); } catch { setBoot("anon"); }
      } catch (e) { setError(message(e)); }
    })();
  }, []);

  if (boot === "loading") return <main><p className="muted">{error || "Loading…"}</p></main>;
  if (boot === "setup") return <Setup onDone={signedIn} />;
  if (!user && inviteToken) return <AcceptInvite token={inviteToken} onDone={signedIn} />;
  if (!user) return <Login onDone={signedIn} />;

  const admin = user.role === "admin";
  const pages: [Page, string][] = user.onboarded
    ? [["dashboard", "Dashboard"], ["strategies", "Strategies"], ["connections", "Connections"], ["activity", "Activity log"],
       ...(admin ? [["admin", "Admin"], ["history", "Backtests"]] as [Page, string][] : []), ["account", "Account"]]
    : [["dashboard", "Get started"], ...(admin ? [["activity", "Activity log"], ["admin", "Admin"]] as [Page, string][] : []), ["account", "Account"]];
  const logout = () => api("auth/logout", "POST").catch(() => undefined).then(signedOut);

  return (
    <main>
      <nav>
        <strong>Autotrader</strong>
        {pages.map(([id, label]) => (
          <button key={id} className={page === id ? "tab current" : "tab"} aria-current={page === id ? "page" : undefined} onClick={() => { setError(""); setPage(id); }}>{label}</button>
        ))}
        <span className="muted who">{user.email}</span>
        <button onClick={logout}>Sign out</button>
      </nav>
      {error && <div className="notice">{error}</div>}
      {!user.onboarded && TRADING.includes(page) && <Onboarding user={user} fail={fail} onDone={() => setUser({ ...user, onboarded: true })} />}
      {user.onboarded && TRADING.includes(page) && <Trading page={page} fail={fail} onNone={notOnboarded} />}
      {page === "activity" && <ActivityLog user={user} fail={fail} />}
      {page === "admin" && user.role === "admin" && <AdminOverview fail={fail} />}
      {page === "admin" && user.role === "admin" && <KillAll fail={fail} />}
      {page === "history" && user.role === "admin" && <Dashboard onSignedOut={signedOut} />}
      {page === "admin" && user.role === "admin" && <Admin me={user} fail={fail} />}
      {page === "account" && <Account user={user} fail={fail} />}
    </main>
  );
}
