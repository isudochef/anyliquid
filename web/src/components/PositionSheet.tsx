// Fomo-style position rows and the sheet a row opens: chart with entry /
// liquidation lines and B/S markers, one card with the numbers, transactions.
import { useEffect, useState } from "react";
import { api, type ClosedPosition, type Config, type History, type Job, type Order, type Position } from "../api";
import { px, signedUsd, usd } from "../format";
import { useLive } from "./AssetScreen";
import { Change, type Tradable } from "./Home";
import { AssetAvatar, Ic } from "./Icons";
import { PriceChart, rangeFor, type ChartMark } from "./PriceChart";
import { Spinner, useSheet, useToast } from "./ui";
import { TpslSheet, type Levels } from "./Tpsl";

const Pct = ({ v }: { v: number | null | undefined }) => v == null ? null
  : <span className={`chg ${v >= 0 ? "up" : "down"}`}><i>{v >= 0 ? "▲" : "▼"}</i>{Math.abs(v).toFixed(2)}%</span>;
const lev = (p: { leverage: number | null }) => p.leverage ? `${Math.round(p.leverage)}x ` : "";
const when = (t: number) => new Date(t * 1000).toLocaleString([], { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });

/** Open position row: asset + "3x Long", margin underneath, value and return on the right. */
export function PositionRow({ p, onOpen }: { p: Position; onOpen: () => void }) {
  return (
    <button className="mrow" onClick={onOpen}>
      <AssetAvatar asset={p.asset} venues={[p.venue]} size={52} />
      <div className="mrow-main">
        <b>{p.asset} <span className={`side-chip ${p.side}`}>{lev(p)}{p.side === "long" ? "Long" : "Short"}</span></b>
        <span className="muted">Margin <span className="hi">{usd(p.margin)}</span></span>
      </div>
      <div className="mrow-right"><b>{usd(p.notional)}</b><Pct v={p.roe} /></div>
    </button>
  );
}

/** How a position closed, when it wasn't the app's own close. */
export const HOW: Record<string, string> = { tp: "Take profit", sl: "Stop loss", liq: "Liquidated",
  venue: "Closed on exchange" };
const howText = (c: ClosedPosition) => c.how && HOW[c.how]
  ? `${HOW[c.how]}${c.estimated ? " · est." : ""}` : null;

/** Closed position row: asset and when it closed, result on the right. */
export function ClosedRow({ c, onOpen }: { c: ClosedPosition; onOpen: () => void }) {
  return (
    <button className="mrow" onClick={onOpen}>
      <AssetAvatar asset={c.asset} venues={[c.venue]} size={52} />
      <div className="mrow-main">
        <b>{c.asset} <span className={`side-chip ${c.side}`}>{lev(c)}{c.side === "long" ? "Long" : "Short"}</span></b>
        <span className="muted">{when(c.closed_at)}{howText(c) && <> · <span className={`how ${c.how}`}>{howText(c)}</span></>}</span></div>
      <div className="mrow-right"><b className={c.pnl >= 0 ? "up" : "down"}>{signedUsd(c.pnl)}</b>
        <Pct v={c.entry_value ? c.pnl / c.entry_value * 100 : null} /></div>
    </button>
  );
}

export type SheetTarget = { kind: "open"; venue: string; asset: string } | { kind: "closed"; c: ClosedPosition };

export function PositionSheet({ target, positions, market, cfg, busy, onDismiss, onClosePos, onTrade, onAsset, onJob }:
  { target: SheetTarget; positions: Position[]; market: Tradable | undefined; cfg: Config; busy: boolean;
    onDismiss: () => void; onClosePos: (p: Position) => void; onTrade: (asset: string, side: "long" | "short") => void;
    onAsset: (asset: string) => void; onJob: (j: Job) => void }) {
  const asset = target.kind === "open" ? target.asset : target.c.asset;
  const venue = target.kind === "open" ? target.venue : target.c.venue;
  const p = target.kind === "open" ? positions.find(x => x.asset === asset && x.venue === venue) : undefined;
  const [hist, setHist] = useState<History | null>(null);
  // an open position that just closed turns into its closed result
  const c = target.kind === "closed" ? target.c
    : !p ? hist?.closed.find(x => x.venue === venue && x.asset === asset) : undefined;
  const [txOpen, setTxOpen] = useState(false);
  const [tpslOpen, setTpslOpen] = useState(false);
  const snap = useLive(asset);
  const toast = useToast();
  const sheet = useSheet(onDismiss);
  useEffect(() => { api<History>("/history").then(setHist).catch(() => {}); }, [p?.size]);
  useEffect(() => {
    const k = (e: KeyboardEvent) => e.key === "Escape" && sheet.close();
    addEventListener("keydown", k); return () => removeEventListener("keydown", k);
  }, [sheet.close]);

  const vs = snap?.venues ?? [];
  const live = vs.find(v => v.venue === venue)?.stats?.mark ?? vs.find(v => v.stats?.mark)?.stats?.mark
    ?? p?.mark ?? market?.price ?? null;
  const vname = cfg.venues.find(v => v.id === venue)?.name ?? venue;
  // fills that belong to this position: since it opened (and until it closed)
  const lot = hist?.open.find(l => l.venue === venue && l.asset === asset);
  const from = c ? c.opened_at : lot?.opened_at ?? 0, to = c ? c.closed_at : Infinity;
  const trades: Order[] = (hist?.trades ?? []).filter(o => o.venue === venue && o.asset === asset && o.status === "filled"
    && o.created_at >= from - 1 && o.created_at <= to + 1);
  const marks: ChartMark[] = trades.map(o => ({ t: o.created_at, side: o.side === "buy" ? "buy" : "sell" }));
  const entry = p?.entry ?? c?.entry;
  const lines = [
    ...(entry ? [{ price: entry, title: "Avg. entry", color: "#3b3934" }] : []),
    ...(p?.liq_price ? [{ price: p.liq_price, title: "Liquidation", color: "#b7791f" }] : []),
    ...(c ? [{ price: c.exit, title: "Exit", color: "#6f6a5f" }] : []),
    ...(p?.tpsl?.tp ? [{ price: p.tpsl.tp, title: "Take profit", color: "#138a4c" }] : []),
    ...(p?.tpsl?.sl ? [{ price: p.tpsl.sl, title: "Stop loss", color: "#d4472f" }] : []),
  ];
  const tpslOk = !!cfg.venues.find(v => v.id === venue)?.tpsl;
  const saveTpsl = async (l: Levels) => {
    setTpslOpen(false);
    try { onJob(await api<Job>("/tpsl", { venue, asset, tp: l.tp, sl: l.sl })); }
    catch (e: any) { toast(e.message, "error"); }
  };
  const side = p?.side ?? c?.side ?? "long";

  const share = async () => {
    const text = p ? `${lev(p)}${side === "long" ? "Long" : "Short"} ${asset} · ${p.roe != null ? `${p.roe >= 0 ? "+" : ""}${p.roe.toFixed(2)}%` : ""} on Anyliquid`
      : c ? `${side === "long" ? "Long" : "Short"} ${asset} closed ${signedUsd(c.pnl)} on Anyliquid` : asset;
    try {
      if (navigator.share) await navigator.share({ text, url: location.origin });
      else { await navigator.clipboard.writeText(`${text} ${location.origin}`); toast("Copied to share"); }
    } catch { /* cancelled */ }
  };

  return (
    <div className="sheet-backdrop" ref={sheet.backRef} onClick={sheet.close}>
      <div className="bsheet pos-sheet" ref={sheet.sheetRef} onClick={e => e.stopPropagation()} role="dialog" aria-label={`${asset} position`}>
        <button className="grabber top" onClick={sheet.close} aria-label="Close" />
        <div className="ps-head">
          <button className="ps-asset" onClick={() => onAsset(asset)}>
            <AssetAvatar asset={asset} venues={[venue]} size={60} />
            <span className="ps-name"><b>{asset} <Ic.back size={18} className="muted flip" /></b>
              {p ? <span className="state-chip open">Open <i className="live-dot" /></span>
                : <span className="state-chip">Closed</span>}</span>
          </button>
          <div className="ps-px"><b>{px(live)}</b><Change v={market?.change_24h ?? null} /></div>
        </div>

        <PriceChart key={asset + (c?.closed_at ?? "")} asset={asset} live={live} compact
          lines={lines} marks={marks} initialRange={rangeFor(from || Date.now() / 1000)} />

        {p || c ? (
          <div className="ps-card">
            <div className="ps-card-body">
              <span className={`side-chip ${side}`}>{lev(p ?? c!)}{side === "long" ? "Long" : "Short"}</span>
              <div className="ps-row">
                <div><b className="ps-big">{usd(p ? p.notional : c!.entry_value)}</b>
                  <span className="muted">{p ? <>Margin {usd(p.margin)}{p.margin_mode && ` · ${p.margin_mode === "isolated" ? "Isolated" : "Cross"}`}</>
                    : <>Held {held(c!.closed_at - c!.opened_at)} · {howText(c!) ? <span className={`how ${c!.how}`}>{howText(c!)}</span> : "closed"} {when(c!.closed_at)}</>}</span></div>
                <div className="r"><b className={`ps-big ${(p ? p.upnl : c!.pnl) >= 0 ? "up" : "down"}`}>{signedUsd(p ? p.upnl : c!.pnl)}</b>
                  <Pct v={p ? p.roe : c!.entry_value ? c!.pnl / c!.entry_value * 100 : null} /></div>
              </div>
              <div className="ps-split" />
              <div className="ps-grid">
                <div><em>Avg. entry</em><b>{px(entry)}</b></div>
                {p ? <div><em>Liq. price</em><b>{p.liq_price ? px(p.liq_price) : "None"}</b></div>
                  : <div><em>Exit</em><b>{px(c!.exit)}</b></div>}
                {p && tpslOk && <>
                  <Level label="Take profit" v={p.tpsl?.tp} p={p} kind="tp" />
                  <Level label="Stop loss" v={p.tpsl?.sl} p={p} kind="sl" />
                </>}
                <div><em>Size</em><b>{qty(Math.abs(p ? p.size : c!.size))} <span className="unit">{asset}</span></b></div>
                <div><em>Exchange</em><b className="name">{vname}</b></div>
              </div>
            </div>
            <div className="ps-actions">
              <button onClick={share}><Ic.share size={20} />Share</button>
              {p && tpslOk && <button disabled={busy} onClick={() => setTpslOpen(true)}><Ic.target size={20} />TP / SL</button>}
              {p && <button className="close" disabled={busy} onClick={() => onClosePos(p)}>{busy ? <Spinner size={18} /> : <Ic.close size={18} />}Close</button>}
            </div>
          </div>
        ) : <div className="empty">This position is closed.</div>}

        <div className="ps-foot">
          <button className="tx-toggle" onClick={() => setTxOpen(o => !o)} disabled={!trades.length}>
            {trades.length} transaction{trades.length === 1 ? "" : "s"} <Ic.updown size={14} /></button>
          {p?.funding != null && <span className="muted"><Ic.info size={15} /> Funding: <b className={p.funding >= 0 ? "up" : "down"}>
            {p.funding >= 0 ? "+" : "-"}{usd(Math.abs(p.funding))}</b></span>}
          {c && <span className="muted">Fees: <b>{usd(c.fees, c.fees < 0.1 ? 3 : 2)}</b></span>}
        </div>
        {txOpen && <div className="tx-list">{trades.slice().reverse().map(o => (
          <div key={o.id} className="tx">
            <span className={`tx-dot ${o.side === "buy" ? "b" : "s"}`}>{o.side === "buy" ? "B" : "S"}</span>
            <span className="tx-main"><b>{o.reduce_only ? "Close" : o.side === "buy" ? "Buy" : "Sell"} {o.size.toLocaleString("en-US", { maximumFractionDigits: 6 })} {asset}</b>
              <span className="muted">{when(o.created_at)} · fee {usd(o.fee + (o.builder_fee || 0), 3)}</span></span>
            <span className="tx-right"><b>{usd(o.notional)}</b><span className="muted">@ {px(o.avg_px)}</span></span>
          </div>))}</div>}

        <div className="cta static ps-cta">
          <button className="cta-short" disabled={busy} onClick={() => onTrade(asset, "short")}>Short</button>
          <button className="cta-long" disabled={busy} onClick={() => onTrade(asset, "long")}>Long</button>
        </div>
      </div>
      {tpslOpen && p && <div onClick={e => e.stopPropagation()}>{/* taps here must not close the position */}
        <TpslSheet side={p.side} entry={p.entry} mark={live ?? p.mark ?? p.entry} lev={p.leverage || 1}
          qty={Math.abs(p.size)} liq={p.liq_price} venueName={vname}
          initial={{ tp: p.tpsl?.tp ?? null, sl: p.tpsl?.sl ?? null }}
          onClose={() => setTpslOpen(false)} onSave={saveTpsl}
          onRemove={() => saveTpsl({ tp: null, sl: null })} /></div>}
    </div>
  );
}

/** Coin amounts: whole numbers when large, a few significant digits when small. */
const qty = (n: number) => n.toLocaleString("en-US", {
  maximumFractionDigits: n >= 1000 ? 0 : n >= 1 ? 4 : 6, maximumSignificantDigits: n >= 1000 ? undefined : 6 });

/** One TP or SL cell: the price in its colour, and what the position makes or
 *  loses if it fires, the way Binance / Bybit show it: ROI (PnL / margin) and $. */
function Level({ label, v, p, kind }: { label: string; v?: number | null; p: Position; kind: "tp" | "sl" }) {
  const dir = p.side === "long" ? 1 : -1;
  const roe = v ? (v / p.entry - 1) * dir * (p.leverage || 1) * 100 : null;
  const usdAt = v ? (v - p.entry) * Math.abs(p.size) * dir : null;
  const sign = (x: number) => (x >= 0 ? "+" : "−");
  return (
    <div className={`lvl ${kind}`}><em>{label}</em>
      <b className={v ? "" : "unset"}>{v ? px(v) : "Not set"}</b>
      {roe != null && usdAt != null &&
        <small>{sign(roe)}{Math.abs(roe).toFixed(Math.abs(roe) < 10 ? 1 : 0)}% ROI · {sign(usdAt)}{usd(Math.abs(usdAt))}</small>}
    </div>);
}

const held = (s: number) => s < 3600 ? `${Math.max(1, Math.round(s / 60))}m` : s < 172800
  ? `${Math.floor(s / 3600)}h ${Math.round(s % 3600 / 60)}m` : `${Math.round(s / 86400)}d`;
