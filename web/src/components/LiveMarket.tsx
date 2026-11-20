import { useEffect, useState } from "react";
import type { Config } from "../api";
import { apr, compact, pct, price } from "../format";
import { VenueIcon } from "./Icons";

type Level = [number, number];
type VenueLive = {
  venue: string; symbol: string; error: string | null;
  book: { bids: Level[]; asks: Level[]; mid: number; spread_bps: number;
          depth_bid_1pct: number; depth_ask_1pct: number } | null;
  stats: { mark: number | null; index: number | null; open_interest_usd: number | null;
           next_funding_ms: number | null; funding_h: number | null; volume_24h: number;
           change_24h: number | null; max_leverage: number } | null;
  book_age_ms: number | null; stats_age_ms: number | null;
};
type Snapshot = { asset: string; ts: number; venues: VenueLive[];
  best_bid: { venue: string; price: number } | null; best_ask: { venue: string; price: number } | null };

const ROWS = 8;

function useLive(asset: string | null, venue?: string) {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [down, setDown] = useState(false);
  useEffect(() => {
    setSnap(null);
    if (!asset) return;
    const q = venue ? `?venue=${encodeURIComponent(venue)}` : "";
    const es = new EventSource(`/api/live/${encodeURIComponent(asset)}${q}`);
    es.onmessage = (e) => { setDown(false); try { setSnap(JSON.parse(e.data)); } catch { /* skip */ } };
    es.onerror = () => setDown(true);          // EventSource reconnects by itself
    return () => es.close();
  }, [asset, venue]);
  return { snap, down };
}

function useNow(ms = 1000) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), ms); return () => clearInterval(t); }, [ms]);
  return now;
}

const countdown = (target: number | null, now: number) => {
  if (!target) return "—";
  const s = Math.max(0, Math.round((target - now) / 1000));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}:${String(sec).padStart(2, "0")}`;
};

const size = (n: number) => n >= 1000 ? Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(n)
  : n.toLocaleString("en-US", { maximumFractionDigits: n >= 10 ? 1 : 4 });

function Ladder({ book }: { book: NonNullable<VenueLive["book"]> }) {
  const asks = book.asks.slice(0, ROWS);
  const bids = book.bids.slice(0, ROWS);
  const cum = (side: Level[]) => side.reduce<number[]>((a, [, s]) => [...a, (a.at(-1) ?? 0) + s], []);
  const ca = cum(asks), cb = cum(bids);
  const max = Math.max(ca.at(-1) ?? 0, cb.at(-1) ?? 0) || 1;
  return (
    <div className="ladder">
      {asks.map(([p, s], i) => ({ p, s, c: ca[i] })).reverse().map(r => (
        <div className="lv ask" key={"a" + r.p}>
          <i style={{ width: `${(r.c / max) * 100}%` }} />
          <span>{price(r.p)}</span><span>{size(r.s)}</span></div>))}
      <div className="lv mid"><span>{price(book.mid)}</span><span className="muted">{book.spread_bps.toFixed(2)} bp</span></div>
      {bids.map(([p, s], i) => (
        <div className="lv bid" key={"b" + p}>
          <i style={{ width: `${(cb[i] / max) * 100}%` }} />
          <span>{price(p)}</span><span>{size(s)}</span></div>))}
    </div>
  );
}

function VenueCard({ v, name, enabled, best, now }:
  { v: VenueLive; name: string; enabled: boolean; best: { bid: boolean; ask: boolean }; now: number }) {
  const st = v.stats, b = v.book;
  const age = v.book_age_ms;
  const health = v.error && !b ? "down" : age == null ? "wait" : age < 2500 ? "ok" : "stale";
  const basis = st?.mark && st?.index ? (st.mark / st.index - 1) * 1e4 : null;
  return (
    <div className="lcard">
      <div className="lhead">
        <VenueIcon venue={v.venue} size={18} />
        <b>{name}</b>
        {!enabled && <span className="tag">view only</span>}
        <span className={`live-dot ${health}`} title={health === "ok" ? `book ${age} ms old`
          : health === "stale" ? `book ${Math.round((age ?? 0) / 1000)}s old` : v.error ?? "connecting"} />
      </div>
      <div className="lmark">
        <span className="big">{price(st?.mark ?? b?.mid)}</span>
        <span className={(st?.change_24h ?? 0) >= 0 ? "pos" : "neg"}>{pct(st?.change_24h)}</span>
      </div>
      <dl className="lstats">
        <div><dt>Index</dt><dd>{price(st?.index)}{basis != null &&
          <em className={basis >= 0 ? "pos" : "neg"}> {basis >= 0 ? "+" : ""}{basis.toFixed(1)}bp</em>}</dd></div>
        <div><dt>Spread</dt><dd>{b ? `${b.spread_bps.toFixed(2)} bp` : "—"}</dd></div>
        <div><dt title="Positive: longs pay shorts">Funding 1h</dt><dd>
          {st?.funding_h != null ? `${(st.funding_h * 100).toFixed(4)}%` : "—"}
          <em className="muted"> {apr(st?.funding_h)}/yr</em></dd></div>
        <div><dt>Next funding</dt><dd>{countdown(st?.next_funding_ms ?? null, now)}</dd></div>
        <div><dt>Open interest</dt><dd>{st?.open_interest_usd ? compact(st.open_interest_usd) : "—"}</dd></div>
        <div><dt>24h volume</dt><dd>{st?.volume_24h ? compact(st.volume_24h) : "—"}</dd></div>
        <div className="wide"><dt>Depth ±1%</dt><dd>{b
          ? <><span className="pos">{compact(b.depth_bid_1pct)}</span> / <span className="neg">{compact(b.depth_ask_1pct)}</span></>
          : "—"}</dd></div>
      </dl>
      {(best.bid || best.ask) && <div className="lbest">
        {best.bid && <span className="pos">Best bid of all venues</span>}
        {best.ask && <span className="neg">Best ask of all venues</span>}</div>}
      {b ? <Ladder book={b} /> : <div className="empty small">{v.error ? `Unavailable (${v.error})` : "Connecting…"}</div>}
    </div>
  );
}

/** Live book + venue stats for one venue, shown only after the user picks it. */
export function VenueLive({ asset, venue, cfg }: { asset: string; venue: string; cfg: Config }) {
  const { snap, down } = useLive(asset, venue);
  const now = useNow();
  const v = snap?.venues.find(x => x.venue === venue);
  const name = cfg.venues.find(x => x.id === venue)?.name ?? venue;
  const enabled = cfg.mode === "paper" || !!cfg.venues.find(x => x.id === venue)?.live;
  if (!v) return <div className="empty small">{down ? "Live data unavailable, retrying…" : `Connecting to ${name}…`}</div>;
  return <div className="venue-live"><VenueCard v={v} name={name} enabled={enabled} best={{ bid: false, ask: false }} now={now} /></div>;
}
