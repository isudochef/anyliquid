import { useEffect, useState } from "react";
import type { Config, Position } from "../api";
import { apr, compact, px, signedUsd, usd } from "../format";
import { AssetAvatar, Ic, VenueIcon } from "./Icons";
import { PriceChart } from "./PriceChart";
import type { Tradable } from "./Home";

type Stats = { mark: number | null; index: number | null; open_interest_usd: number | null;
  funding_h: number | null; volume_24h: number; change_24h: number | null; max_leverage: number };
type Snapshot = { venues: { venue: string; error: string | null; stats: Stats | null;
  book: { mid: number; spread_bps: number } | null }[] };

/** Live marks / OI / funding for every venue listing the asset (server-sent events). */
export function useLive(asset: string | null) {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  useEffect(() => {
    setSnap(null);
    if (!asset) return;
    const es = new EventSource(`/api/live/${encodeURIComponent(asset)}`);
    es.onmessage = (e) => { try { setSnap(JSON.parse(e.data)); } catch { /* skip */ } };
    return () => es.close();
  }, [asset]);
  return snap;
}

export function PositionRow({ p, onClose, onOpen }: { p: Position; onClose?: (p: Position) => void; onOpen?: () => void }) {
  const roe = p.margin ? (p.upnl / p.margin) * 100 : null;
  return (
    <div className="prow" onClick={onOpen} role={onOpen ? "button" : undefined}>
      <AssetAvatar asset={p.asset} venues={[p.venue]} size={44} />
      <div className="prow-main">
        <div className="arow-name"><b>{p.asset}</b>
          <span className={`side-chip ${p.side}`}>{p.leverage ? `${Math.round(p.leverage)}x ` : ""}{p.side === "long" ? "Long" : "Short"}</span></div>
        <div className="muted">Avg. entry: {px(p.entry)}{p.liq_price ? ` · Liq. ${px(p.liq_price)}` : ""}</div>
      </div>
      <div className="arow-px">
        <b>{usd(p.notional)}</b>
        <span className={p.upnl >= 0 ? "up" : "down"}>{signedUsd(p.upnl)}{roe != null && ` (${roe.toFixed(1)}%)`}</span>
      </div>
      {onClose && <button className="pill-btn" onClick={(e) => { e.stopPropagation(); onClose(p); }}>Close</button>}
    </div>
  );
}

export function AssetScreen({ m, cfg, positions, watched, onWatch, onBack, renderTrade, onClose, busy }:
  { m: Tradable; cfg: Config; positions: Position[]; watched: boolean; onWatch: () => void; onBack: () => void;
    renderTrade: (side: "buy" | "sell", oi: number | null, live: number, close: () => void) => React.ReactNode;
    onClose: (p: Position) => void; busy: boolean }) {
  const snap = useLive(m.asset);
  const [side, setSide] = useState<"buy" | "sell" | null>(null);
  const [tab, setTab] = useState<"venues" | "position" | "about">(positions.length ? "position" : "venues");
  const [copied, setCopied] = useState(false);
  const rows = (snap?.venues ?? []).filter(v => m.tradable.includes(v.venue));
  const marks = rows.map(v => v.stats?.mark ?? v.book?.mid).filter((x): x is number => !!x);
  const ref = rows.find(v => v.venue === "hyperliquid")?.stats?.mark ?? marks[0] ?? null;
  const live = ref ?? m.price;
  const chg = m.change_24h;
  const chgUsd = chg != null ? live - live / (1 + chg / 100) : null;
  const oi = rows.reduce((s, v) => s + (v.stats?.open_interest_usd ?? 0), 0);
  const name = (id: string) => cfg.venues.find(v => v.id === id)?.name ?? id;
  const fee = (id: string) => cfg.venues.find(v => v.id === id)?.taker_bps;

  const share = async () => {
    const url = location.href;
    try {
      if (navigator.share) await navigator.share({ title: `${m.asset} perps`, url });
      else { await navigator.clipboard.writeText(url); setCopied(true); setTimeout(() => setCopied(false), 1500); }
    } catch { /* cancelled */ }
  };

  return (
    <div className="screen asset">
      <header className="asset-top">
        <button className="icon-btn" onClick={onBack} aria-label="Back"><Ic.back size={26} /></button>
        <AssetAvatar asset={m.asset} venues={m.tradable} size={56} />
        <div className="asset-title">
          <div className="arow-name"><b>{m.asset}</b><span className="lev">{Math.round(m.lev)}x</span></div>
          <div className="muted">{m.tradable.length === 1 ? `on ${name(m.tradable[0])}` : `on ${m.tradable.length} exchanges`}</div>
        </div>
        <button className={`icon-btn ${watched ? "starred" : ""}`} onClick={onWatch} aria-label="Watchlist">
          {watched ? <Ic.starFill size={26} /> : <Ic.star size={26} />}</button>
        <button className="icon-btn" onClick={share} aria-label="Share">{copied ? <span className="small">Copied</span> : <Ic.share size={26} />}</button>
      </header>

      <div className="asset-price">
        <div>
          <div className="big-px">{px(live)}</div>
          <div className={`chg-line ${(chg ?? 0) >= 0 ? "up" : "down"}`}>
            {chg != null ? <>{chg >= 0 ? "▲" : "▼"} {px(Math.abs(chgUsd!))} ({Math.abs(chg).toFixed(2)}%)</> : "—"}
            <span className="muted"> 24h</span></div>
        </div>
        <div className="oi">
          <div><Ic.swap size={20} className="muted" /> <b>{oi ? compact(oi) : "—"}</b></div>
          <div className="muted">Open interest</div>
        </div>
      </div>

      <PriceChart asset={m.asset} live={ref} />

      <nav className="tabs3 sub">
        <button className={tab === "venues" ? "on" : ""} onClick={() => setTab("venues")}>Exchanges ({m.tradable.length})</button>
        <button className={tab === "position" ? "on" : ""} onClick={() => setTab("position")}>Position{positions.length ? ` (${positions.length})` : ""}</button>
        <button className={tab === "about" ? "on" : ""} onClick={() => setTab("about")}>About</button>
      </nav>

      <div className="tab-body">
        {tab === "venues" && <>
          <div className="list-head"><span>Exchange</span><span>Price · funding/yr</span></div>
          {m.tradable.map(id => {
            const v = rows.find(r => r.venue === id);
            const vm = m.venues.find(x => x.venue === id);
            const mark = v?.stats?.mark ?? v?.book?.mid ?? vm?.mark ?? null;
            const f = v?.stats?.funding_h ?? vm?.funding_h ?? null;
            return (
              <div key={id} className="vrow2">
                <span className="vlogo"><VenueIcon venue={id} size={30} /></span>
                <div className="prow-main">
                  <div className="arow-name"><b>{name(id)}</b><span className="lev">{Math.round(vm?.max_leverage ?? 0)}x</span></div>
                  <div className="muted">Fee {fee(id) != null ? `${(fee(id)! / 100).toFixed(3)}%` : "—"}
                    {v?.stats?.open_interest_usd ? ` · OI ${compact(v.stats.open_interest_usd)}` : ""}</div>
                </div>
                <div className="arow-px">
                  <b>{px(mark)}</b>
                  <span className={f == null ? "muted" : f >= 0 ? "down" : "up"} title="Positive: longs pay shorts">{apr(f)}</span>
                </div>
              </div>);
          })}
          <p className="note">Every order goes to the exchange where it costs least: fees, price and funding, plus moving your cash there.</p>
        </>}
        {tab === "position" && (positions.length
          ? positions.map(p => <PositionRow key={p.venue} p={p} onClose={busy ? undefined : onClose} />)
          : <div className="empty">No open {m.asset} position.<br />Go long if you think it rises, short if it falls.</div>)}
        {tab === "about" && <dl className="about">
          <div><dt>Market</dt><dd>{m.asset}-USD perpetual</dd></div>
          <div><dt>Category</dt><dd>{m.category === "tradfi" ? "Stocks & commodities" : "Crypto"}</dd></div>
          <div><dt>24h volume</dt><dd>{compact(m.volume_24h)}</dd></div>
          <div><dt>Open interest</dt><dd>{oi ? compact(oi) : "—"}</dd></div>
          <div><dt>Max leverage</dt><dd>{Math.round(m.lev)}x</dd></div>
          <div><dt>Exchanges</dt><dd>{m.tradable.map(name).join(", ")}</dd></div>
          <p className="note">A perpetual tracks the price of {m.asset} with no expiry. Long profits when it rises, short when it falls. Leverage multiplies both gains and losses; if losses reach your margin, the position is liquidated.</p>
        </dl>}
      </div>

      <div className="cta">
        <button className="cta-short" disabled={busy} onClick={() => setSide("sell")}>Short</button>
        <button className="cta-long" disabled={busy} onClick={() => setSide("buy")}>Long</button>
      </div>
      {side && renderTrade(side, oi || null, live, () => setSide(null))}
    </div>
  );
}
