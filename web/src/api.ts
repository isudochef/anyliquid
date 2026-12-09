// Thin client for the FastAPI server, plus the shapes it returns.
let token: string | null = null;
export const setToken = (t: string | null) => { token = t; };

// Our session survives reloads so a returning user skips the sign-in round
// trips. It is a trade-only bearer token (withdrawals still need the wallet);
// the server expires it after 7 days and any 401 drops it.
export type Session = { token: string; address: string; email: string | null;
  solana_address: string | null; exp: number };
const SESSION_KEY = "session:v1";
export function loadSession(): Session | null {
  try {
    const s = JSON.parse(localStorage.getItem(SESSION_KEY) || "null") as Session | null;
    return s && s.token && s.exp * 1000 > Date.now() + 3600_000 ? s : null;
  } catch { return null; }
}
export function saveSession(s: Session | null) {
  try { s ? localStorage.setItem(SESSION_KEY, JSON.stringify(s)) : localStorage.removeItem(SESSION_KEY); }
  catch { /* storage blocked: session lasts until reload */ }
}
const tokenExp = (t: string) => {
  try { return JSON.parse(atob(t.split(".")[1].replace(/-/g, "+").replace(/_/g, "/"))).exp as number; }
  catch { return 0; }
};
export const sessionFor = (t: string, address: string, email: string | null,
  solana_address: string | null): Session => ({ token: t, address, email, solana_address, exp: tokenExp(t) });

/** Move to cash: fee in USD and seconds, from our own past moves when we have them. */
export type ExitEst = { fee: number; eta_s: number; source: "history" | "estimate"; samples: number };

export async function api<T = any>(path: string, body?: unknown): Promise<T> {
  const r = await fetch(`/api${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: { "content-type": "application/json",
      ...(token ? { authorization: `Bearer ${token}` } : {}) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && token && !path.startsWith("/auth/")) {
    token = null; saveSession(null);
    dispatchEvent(new Event("session-expired"));
  }
  if (!r.ok) throw new Error(data.detail ? String(data.detail)
    : [502, 503, 504].includes(r.status) ? "Anyliquid is updating. Try again in a minute." : `HTTP ${r.status}`);
  return data as T;
}

export type VenueInfo = { id: string; name: string; chain: string; settle: string;
  taker_bps: number; live: boolean; notes: string[]; tpsl?: boolean;
  rails: Record<"first" | "repeat", { id: string; label: string; eta_s: number; min_usd: number }> };
export type Config = { mode: "paper" | "live"; privy_app_id: string | null; gasless?: boolean; hip3_live?: boolean;
  venues: VenueInfo[]; paper_time_scale: number; max_trade_usd: number | null };
export type VenueMarket = { venue: string; symbol: string; mark: number;
  funding_h: number | null; max_leverage: number; hip3?: boolean };
export type AssetRow = { asset: string; category: string; price: number;
  change_24h: number | null; volume_24h: number; max_leverage: number; venues: VenueMarket[] };
export type Position = { venue: string; asset: string; symbol: string; size: number; entry: number;
  mark: number | null; leverage: number | null; liq_price: number | null; side: "long" | "short";
  notional: number; upnl: number; margin: number | null; roe: number | null;
  margin_mode: "cross" | "isolated" | null; funding: number | null;
  tpsl?: { tp: number | null; sl: number | null } | null };
export type VenueState = { venue: string; name: string; exists: boolean; equity: number; free: number;
  status: string; error: string | null; positions: Position[] };
export type Transfer = { id: number; src: string; dst: string; amount: number; fee: number; rail: string;
  status: string; created_at: number; meta: { receive?: number; sent?: boolean } };
/** What the user chose to show: null fields fall back to the generated handle / avatar. */
export type Me = { username: string | null; avatar: string | null };

export type Portfolio = { cash: number; spendable: number; in_transit: number; transfers: Transfer[];
  equity: number; venue_equity: number; upnl: number;
  /** Money one hop from a venue, e.g. USDC in the Solana wallet after a Pacifica deposit stopped halfway. */
  parked?: Record<string, number>;
  exits?: Record<string, ExitEst>;
  parked_exits?: Record<string, ExitEst>;
  venues: Record<string, VenueState>; positions: Position[]; pending_jobs: Job[] };
export type Rail = { rail: string; label: string; eta_s: number; send: number; receive: number;
  fee: number; activation_fee: number; source: string };
export type Route = { venue: string; venue_name: string; symbol: string | null; feasible: boolean;
  reason: string | null; price: number | null; slippage_bps: number; notional: number; qty: number;
  fee: number; builder_fee: number; funding_h: number | null; funding_cost: number;
  free_on_venue: number; margin_needed: number; shortfall: number; rail: Rail | null;
  sources?: { venue: string; name: string; send: number; fee: number; receive: number; eta_s: number }[];
  needs_onboarding: boolean; eta_s: number; total_cost: number; slippage_cost: number; price_diff: number;
  score: number; tags: string[] };
export type Quote = { asset: string; side: string; margin: number; leverage: number; cash: number;
  best: string | null; routes: Route[] };
export type Step = { id: string; label: string; status: "pending" | "running" | "done" | "failed";
  detail: string | null; eta_s: number | null; started_at: number | null };
export type Action = { kind: "sign" | "transactions" | "input"; label?: string;
  // input: the user types something (an exchange's invite code); answered from JobSheet
  id?: string; message?: string; placeholder?: string; error?: string | null;
  requests?: { id: string; kind: "typed_data" | "message" | "solana_message" | "solana_transaction";
    label: string; typed_data?: any; message?: string; message_b64?: string; transaction_b64?: string }[];
  transactions?: { chainId: number; to: string; data: string; value: string; label?: string }[] };
export type Job = { id: string; kind: string; status: "running" | "action_required" | "done" | "failed";
  params: any; steps: Step[]; action: Action | null; result: any; error: string | null };
export type Move = { id: number; src: string; dst: string; amount: number; fee: number; rail: string;
  status: string; created_at: number };
export type Order = { id: number; venue: string; asset: string; side: string; size: number;
  notional: number; avg_px: number; fee: number; builder_fee: number; reduce_only: number;
  status: string; error: string | null; created_at: number; realized_pnl?: number | null; leverage?: number | null };
export type ClosedPosition = { venue: string; asset: string; side: "long" | "short"; size: number;
  entry: number; exit: number; pnl: number; gross_pnl: number; fees: number; entry_value: number;
  opened_at: number; closed_at: number; fills: number; leverage: number | null;
  how?: "app" | "tp" | "sl" | "liq" | "venue"; estimated?: boolean };
export type OpenLot = { venue: string; asset: string; side: "long" | "short"; entry: number; size: number;
  opened_at: number; fees: number; leverage: number | null };
export type History = { closed: ClosedPosition[]; open: OpenLot[]; trades: Order[] };
