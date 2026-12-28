export class Unauthorized extends Error {}
export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

/** Calls the API with the session cookie. Throws ApiError carrying the server's explanation. */
export async function api<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const r = await fetch(`/api/${path}`, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (r.status === 401 && !path.startsWith("auth/login")) throw new Unauthorized();
  if (!r.ok) {
    let detail = `Request failed (HTTP ${r.status})`;
    try {
      const j = await r.json();
      if (typeof j.detail === "string") detail = j.detail;
    } catch { /* not JSON */ }
    throw new ApiError(r.status, detail);
  }
  return r.json();
}

export const pct = (v?: number | null) => (v == null || Number.isNaN(v) ? "–" : (v * 100).toFixed(1) + "%");
export const num = (v?: number | null, d = 2) =>
  v == null ? "–" : v.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
export const when = (s: string) =>
  new Date(s).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

export type User = { id: number; email: string; role: "admin" | "user"; status: string; created_at: string; onboarded?: boolean };
export type Exchange = {
  id: string; name: string; currency: string; asset_class: string; paper: boolean; default_symbols: string[]; symbol_hint: string; always_open: boolean; timeframes: string[];
  fields: { name: string; label: string; secret: boolean }[]; setup_steps: string[];
};
export type Connection = {
  id: number; exchange: string; label: string; key_hint: string; budget: number; currency: string; status: string;
  status_detail: string; last_checked_at: string | null; paused: boolean; pause_reason: string; killed: boolean; account_equity?: number;
};
export type Instance = {
  id: number; connection_id: number; name: string; strategy: string; params: Record<string, number>; symbols: string[];
  allocation_pct: number; enabled: boolean; wind_down: boolean; paused: boolean; pause_reason: string;
  max_position_pct: number; max_gross_exposure_pct: number; max_daily_loss_pct: number; max_drawdown_pct: number;
  max_orders_per_day: number; exits: Record<string, number>; timeframe: "1d" | "1h";
};
export type ExitSetting = { label: string; type: "pct" | "int"; min: number; max: number; help: string };
export type Holding = { symbol: string; qty: number; avg_price: number; price: number | null; market_value: number; unrealised: number };
export type InstanceSummary = Instance & {
  allocated: number; equity: number; cash: number; profit: number;
  last_run: { date: string; status: string; detail: string } | null; positions: Holding[];
  last_decision: Decision | null;
};
export type Decision = {
  ts: string; bar_date: string; last_bar: string; target_weights: Record<string, number>; reasons: Record<string, string>;
  orders: { symbol: string; side: string; qty: number }[]; rejected: { symbol: string; side: string; qty: number; reason: string }[];
};
export type Summary = {
  connection: Connection; account: { equity: number; cash: number; ts: string } | null;
  instances: InstanceSummary[]; unallocated: number;
};
export type EquityData = { account: [number, number][]; benchmark: [number, number][]; instances: { id: number; name: string; points: [number, number, number | null][] }[] };
export type OrderRow = { id: number; created_at: string; strategy: string; symbol: string; side: string; qty: number; status: string; filled_qty: number; filled_avg_price: number | null };
export type ParamRule = { label: string; type: "int" | "float"; default: number; min: number; max: number; help: string };
export type Catalogue = {
  strategies: { id: string; label: string; description: string; how: string[]; notes: string[]; params: Record<string, ParamRule> }[];
  limit_ceilings: Record<string, number>; exit_settings: Record<string, ExitSetting>; hourly_order_factor: number;
};
export type BacktestSide = { total_return: number | null; cagr: number | null; max_drawdown: number | null; end_value: number };
export type BacktestResult = {
  from: string; to: string; days: number; timeframe: "1d" | "1h"; start_cash: number; currency: string; strategy: BacktestSide; hold: BacktestSide;
  trades: number; exit_sales: number; refused: number; days_invested_pct: number; fee_bps: number; slippage_bps: number;
  points: [string, number, number][]; last_trades: { date: string; symbol: string; side: string; qty: number; price: number }[];
};
export const message = (e: unknown) => (e instanceof ApiError ? e.message : String(e));
export const signed = (v: number, d = 2) => (v > 0 ? "+" : v < 0 ? "−" : "") + num(Math.abs(v), d);
