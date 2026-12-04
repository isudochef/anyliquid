// rounds first, so a value that shows as zero never gets a sign ("-$0.00")
const round = (n: number, dp: number) => { const r = Math.round(n * 10 ** dp) / 10 ** dp; return r === 0 ? 0 : r; };

export const usd = (n: number | null | undefined, dp = 2) =>
  n == null || !isFinite(n) ? "—"
    : (round(n, dp) < 0 ? "-$" : "$") + Math.abs(round(n, dp)).toLocaleString("en-US",
      { minimumFractionDigits: dp, maximumFractionDigits: dp });

export const signedUsd = (n: number, dp = 2) => (round(n, dp) > 0 ? "+" : "") + usd(n, dp);

/** Price with precision that scales with size: 60,743 · 1,705.3 · 62.775 · 0.50142 */
export function price(n: number | null | undefined) {
  if (n == null || !isFinite(n)) return "—";
  const a = Math.abs(n);
  const dp = a >= 10000 ? 0 : a >= 1000 ? 1 : a >= 100 ? 2 : a >= 1 ? 3 : a >= 0.01 ? 5 : 7;
  return n.toLocaleString("en-US", { minimumFractionDigits: dp, maximumFractionDigits: dp });
}
export const px = (n: number | null | undefined) => n == null || !isFinite(n) ? "—" : (n < 0 ? "-$" : "$") + price(Math.abs(n));

export const pct = (n: number | null | undefined, dp = 2) =>
  n == null || !isFinite(n) ? "—" : `${n > 0 ? "+" : ""}${n.toFixed(dp)}%`;

export const compact = (n: number) =>
  "$" + Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(n);

export function eta(s: number) {
  if (s < 2) return "instant";
  if (s < 60) return `~${Math.round(s)}s`;
  return `~${Math.round(s / 60)} min`;
}

// funding: hourly fraction -> annualized percent
export const apr = (h: number | null | undefined) =>
  h == null ? "—" : `${(h * 24 * 365 * 100).toFixed(1)}%`;

export const VENUE_COLORS: Record<string, string> = {
  hyperliquid: "var(--v-hl)", lighter: "var(--v-lighter)",
  pacifica: "var(--v-pacifica)", aster: "var(--v-aster)", perpl: "var(--v-perpl)",
  arcus: "var(--v-arcus)",
  risex: "var(--v-risex)",
  veranta: "var(--v-veranta)",
  katana: "var(--v-katana)",
};
