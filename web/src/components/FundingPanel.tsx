import { useEffect, useState } from "react";
import { api, type Config } from "../api";
import { compact, pct, px, usd } from "../format";
import { VenueIcon } from "./Icons";

// Funding and basis across the whole market (server: app/coingecko.py). Rows for
// exchanges we route to carry the exchange's own price and funding; everything
// else on the board, the spot price and the Solana onchain price come from the
// CoinGecko API.
type Row = { id: string; name: string; venue: string | null; chain: string; price: number | null;
  index: number | null; premium_pct: number | null; funding_h: number | null; period_h: number | null;
  funding_source: "exchange" | "coingecko"; oi_usd: number | null; volume_usd: number | null };
type Board = { asset: string; at: number; coin_id: string | null; rwa_id: string | null;
  spot: { usd: number; updated_at: number | null } | null;
  solana: { usd: number; mint: string; liquidity_usd: number | null; vs_spot_pct?: number;
    pool: { name: string; dex: string; address: string; liquidity_usd: number | null } | null } | null;
  rows: Row[]; onchain: boolean; loading: boolean; exchanges_loaded: number; exchanges_total: number };

const DAYS = [1, 7, 30];
const CG = "https://www.coingecko.com/en/api?utm_source=anyliquid&utm_medium=referral";
const dexName = (id: string) => id.replace(/[-_]/g, " ").replace(/\b\w/g, c => c.toUpperCase());

/** What holding `size` dollars costs in funding over `days`: + you pay, - you are paid. */
const holdCost = (r: Row, size: number, days: number, long: boolean) =>
  r.funding_h == null ? null : r.funding_h * size * days * 24 * (long ? 1 : -1);

export function FundingPanel({ asset, cfg, tradable }: { asset: string; cfg: Config; tradable: string[] }) {
  const [board, setBoard] = useState<Board | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [long, setLong] = useState(true);
  const [size, setSize] = useState("1000");
  const [days, setDays] = useState(7);

  useEffect(() => {
    let live = true;
    setBoard(null);
    const load = () => api<Board>(`/funding/${encodeURIComponent(asset)}`)
      .then(b => { if (live) { setBoard(b); setErr(null); } })
      .catch(e => { if (live) setErr(String(e.message ?? e)); });
    load();
    const t = setInterval(() => { if (document.visibilityState === "visible") load(); }, 15000);
    return () => { live = false; clearInterval(t); };
  }, [asset]);

  const n = Math.max(0, Number(size) || 0);
  const rows = (board?.rows ?? []).map(r => ({ r, cost: holdCost(r, n, days, long) }))
    .sort((a, b) => (a.cost ?? Infinity) - (b.cost ?? Infinity));
  const ours = rows.find(x => x.cost != null && x.r.venue && tradable.includes(x.r.venue));
  const market = rows.find(x => x.cost != null);
  const money = (c: number) => c > 0.005 ? `Pay ${usd(c)}` : c < -0.005 ? `Earn ${usd(-c)}` : "$0.00";
  const period = days === 1 ? "a day" : `${days} days`;

  return (
    <div className="fund">
      <div className="fund-controls">
        <div className="seg">
          <button className={long ? "on" : ""} onClick={() => setLong(true)}>Long</button>
          <button className={!long ? "on" : ""} onClick={() => setLong(false)}>Short</button>
        </div>
        <label className="fund-size"><span>$</span>
          <input inputMode="decimal" value={size} aria-label="Position size in dollars"
            onChange={e => setSize(e.target.value.replace(/[^0-9.]/g, ""))} /></label>
        <div className="chips">{DAYS.map(d =>
          <button key={d} className={days === d ? "on" : ""} onClick={() => setDays(d)}>{d}d</button>)}</div>
      </div>

      {ours && market && <div className="fund-answer">
        <div className="muted">Holding a {usd(n, 0)} {long ? "long" : "short"} for {period}</div>
        <div className="fund-best"><VenueIcon venue={ours.r.venue!} size={22} /><b>{ours.r.name}</b>
          <span className={ours.cost! > 0 ? "down" : "up"}>{money(ours.cost!)}</span></div>
        <div className="muted small">{market.r.id === ours.r.id
          ? `Cheapest of all ${rows.filter(x => x.cost != null).length} exchanges on this board.`
          : `Cheapest we route to. ${market.r.name} is lower across the market: ${money(market.cost!).toLowerCase()}.`}</div>
      </div>}

      {board && (board.spot || board.solana) && <dl className="fund-ref">
        {board.spot && <div><dt>Spot price</dt><dd>{px(board.spot.usd)}</dd></div>}
        {board.solana && <div><dt>On Solana{board.solana.pool ? ` · ${dexName(board.solana.pool.dex)}` : ""}</dt>
          <dd>{px(board.solana.usd)}{board.solana.vs_spot_pct != null &&
            <span className="muted"> {pct(board.solana.vs_spot_pct)} vs spot</span>}</dd></div>}
        {board.solana?.liquidity_usd ? <div><dt>Solana pool liquidity</dt><dd>{compact(board.solana.liquidity_usd)}</dd></div> : null}
      </dl>}

      <div className="list-head"><span>Exchange · premium to index</span><span>{days}d funding · per year</span></div>
      {!board && !err && <div className="empty">Loading funding rates…</div>}
      {err && !board && <div className="empty">Funding rates are unavailable right now.</div>}
      {rows.map(({ r, cost }) => (
        <div key={r.id} className={`vrow2 ${r.venue ? "" : "fund-ext"}`}>
          <span className="vlogo">{r.venue ? <VenueIcon venue={r.venue} size={30} /> : <b className="fund-mono">{r.name[0]}</b>}</span>
          <div className="prow-main">
            <div className="arow-name"><b>{r.name}</b>
              {r.chain === "Solana" && <span className="lev">Solana</span>}
              {!r.venue && <span className="fund-tag">not connected</span>}</div>
            <div className="muted">{r.premium_pct != null ? pct(r.premium_pct, 3) : "—"}
              {r.oi_usd ? ` · OI ${compact(r.oi_usd)}` : ""}</div>
          </div>
          <div className="arow-px">
            <b className={cost == null ? "muted" : cost > 0.005 ? "down" : cost < -0.005 ? "up" : ""}>{cost == null ? "—" : money(cost)}</b>
            <span className="muted" title="Positive: longs pay shorts">
              {r.funding_h == null ? "—" : `${r.funding_source === "coingecko" ? "≈ " : ""}${pct(r.funding_h * 24 * 365 * 100, 1)}`}</span>
          </div>
        </div>))}
      {board?.loading && <p className="note">Loading the rest of the market: {board.exchanges_loaded} of {board.exchanges_total} exchanges so far.</p>}

      <p className="note">Funding is paid between longs and shorts, usually every hour. A positive rate means longs pay.
        The cost assumes today's rate holds, and rates change. Rows marked ≈ use the exchange's standard funding period.
        Premium is how far the perp trades from the exchange's own index price.</p>
      <p className="note fund-credit">Spot price, Solana onchain price, open interest and funding on exchanges marked
        "not connected": <a href={CG} target="_blank" rel="noopener noreferrer">Data provided by CoinGecko</a>.
        {cfg.mode === "paper" ? " Paper mode: prices are real, trades are simulated." : ""}</p>
    </div>
  );
}
