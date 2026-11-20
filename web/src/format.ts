export const usd = (n: number | null | undefined, dp = 2) =>
  n == null || !isFinite(n) ? "—"
    : (n < 0 ? "-$" : "$") + Math.abs(n).toLocaleString("en-US",
      { minimumFractionDigits: dp, maximumFractionDigits: dp });

export const signedUsd = (n: number, dp = 2) => (n > 0 ? "+" : "") + usd(n, dp);

export function price(n: number | null | undefined) {
  if (n == null || !isFinite(n)) return "—";
  const a = Math.abs(n);
  const dp = a >= 1000 ? 1 : a >= 1 ? 3 : a >= 0.01 ? 5 : 7;
  return n.toLocaleString("en-US", { minimumFractionDigits: Math.min(dp, 2), maximumFractionDigits: dp });
}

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
  pacifica: "var(--v-pacifica)", aster: "var(--v-aster)",
};
