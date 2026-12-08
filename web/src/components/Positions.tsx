import { useEffect, useMemo, useState } from "react";
import { api, type Config, type History, type Position } from "../api";
import { px, signedUsd, usd } from "../format";
import { AssetAvatar, Ic } from "./Icons";
import { ClosedRow, PositionRow, type SheetTarget } from "./PositionSheet";
import { useSheet } from "./ui";

const coins = (n: number, asset: string) =>
  `${Math.abs(n).toLocaleString("en-US", { maximumFractionDigits: Math.abs(n) >= 100 ? 1 : Math.abs(n) >= 1 ? 3 : 5 })} ${asset}`;
const funding = (f: number | null) => f == null ? <span className="muted">—</span>
  : <span className={Math.abs(f) < 0.005 ? "" : f > 0 ? "up" : "down"}>{f >= 0 ? "+" : "-"}{usd(Math.abs(f))}</span>;

/** One open position with everything an exchange's positions table shows. */
export function PositionCard({ p, venueName, onClose, onOpen, busy }:
  { p: Position; venueName: string; onClose?: (p: Position) => void; onOpen?: () => void; busy?: boolean }) {
  const up = p.upnl >= 0;
  return (
    <div className="pcard">
      <button className="pcard-head" onClick={onOpen} disabled={!onOpen}>
        <AssetAvatar asset={p.asset} venues={[p.venue]} size={46} />
        <div className="prow-main">
          <div className="arow-name"><b>{p.asset}</b>
            <span className={`side-chip ${p.side}`}>{p.leverage ? `${Math.round(p.leverage)}x ` : ""}{p.side === "long" ? "Long" : "Short"}</span></div>
          <div className="muted">on {venueName}</div>
        </div>
        <div className="arow-px">
          <b className={up ? "up" : "down"}>{signedUsd(p.upnl)}</b>
          <span className={up ? "up" : "down"}>{p.roe != null ? `${p.roe >= 0 ? "+" : ""}${p.roe.toFixed(1)}%` : ""}</span>
        </div>
      </button>
      <dl className="pgrid">
        <div><dt>Size</dt><dd>{coins(p.size, p.asset)}</dd></div>
        <div><dt>Position value</dt><dd>{usd(p.notional)}</dd></div>
        <div><dt>Entry price</dt><dd>{px(p.entry)}</dd></div>
        <div><dt>Mark price</dt><dd>{px(p.mark)}</dd></div>
        <div><dt>Liq. price</dt><dd className={p.liq_price ? "warn" : "muted"}>{p.liq_price ? px(p.liq_price) : "—"}</dd></div>
        <div><dt>Margin</dt><dd>{usd(p.margin)}{p.margin_mode && <em> {p.margin_mode === "isolated" ? "Isolated" : "Cross"}</em>}</dd></div>
        <div><dt title="Funding paid or received since the position opened">Funding</dt><dd>{funding(p.funding)}</dd></div>
        <div><dt>ROE</dt><dd className={up ? "up" : "down"}>{p.roe != null ? `${p.roe >= 0 ? "+" : ""}${p.roe.toFixed(2)}%` : "—"}</dd></div>
      </dl>
      {onClose && <button className="pcard-close" disabled={busy} onClick={() => onClose(p)}>Close position</button>}
    </div>
  );
}

type Sort = "value" | "pnl" | "asset";
type Tab = "open" | "closed";

export function PositionsScreen({ positions, cfg, busy, onOpen, onClose, onCloseAll, initialTab, onPosition }:
  { positions: Position[]; cfg: Config; busy: boolean; onOpen: (a: string) => void; initialTab?: string;
    onPosition: (t: SheetTarget) => void;
    onClose: (p: Position) => void; onCloseAll: (ps: Position[]) => void }) {
  const [sort, setSort] = useState<Sort>("value");
  const [tab, setTab] = useState<Tab>(initialTab === "closed" || initialTab === "history" ? "closed" : "open");
  const [hist, setHist] = useState<History | null>(null);
  useEffect(() => { if (tab !== "open") api<History>("/history").then(setHist).catch(() => {}); },
    [tab, positions.length]);
  const [confirm, setConfirm] = useState(false);
  const confirmSheet = useSheet(() => setConfirm(false));
  const rows = useMemo(() => [...positions].sort((a, b) =>
    sort === "pnl" ? b.upnl - a.upnl : sort === "asset" ? a.asset.localeCompare(b.asset) : b.notional - a.notional),
  [positions, sort]);
  const t = positions.reduce((s, p) => ({ upnl: s.upnl + p.upnl, value: s.value + p.notional,
    margin: s.margin + (p.margin ?? 0), funding: s.funding + (p.funding ?? 0) }), { upnl: 0, value: 0, margin: 0, funding: 0 });
  const roe = t.margin ? t.upnl / t.margin * 100 : null;

  return (
    <div className="screen">
      <header className="page-head"><h1>Positions</h1>
        {tab === "open" && positions.length > 0 && <button className="pill-btn danger" disabled={busy} onClick={() => setConfirm(true)}>Close all</button>}</header>
      <div className="tabs3 sub">
        {(["open", "closed"] as Tab[]).map(k => <button key={k} className={tab === k ? "on" : ""} onClick={() => setTab(k)}>
          {{ open: `Open${positions.length ? ` ${positions.length}` : ""}`, closed: "Closed" }[k]}</button>)}
      </div>

      {tab === "closed" ? <ClosedTab h={hist} onPosition={onPosition} />
      : positions.length > 0 ? <>
        <div className="pos-hero">
          <div className="muted">Unrealized PnL</div>
          <div className={`pos-pnl ${t.upnl >= 0 ? "up" : "down"}`}>{signedUsd(t.upnl)}
            {roe != null && <span> {roe >= 0 ? "+" : ""}{roe.toFixed(2)}%</span>}</div>
          <div className="pf-stats three">
            <div><span>Position value</span><b>{usd(t.value)}</b></div>
            <div><span>Margin</span><b>{usd(t.margin)}</b></div>
            <div><span>Funding</span><b>{funding(t.funding)}</b></div>
          </div>
        </div>
        <div className="sortbar">
          <span className="muted">{positions.length} open</span>
          {(["value", "pnl", "asset"] as Sort[]).map(s => <button key={s} className={sort === s ? "on" : ""} onClick={() => setSort(s)}>
            {{ value: "Value", pnl: "PnL", asset: "A–Z" }[s]}</button>)}
        </div>
        {rows.map(p => <PositionRow key={p.venue + p.asset} p={p}
          onOpen={() => onPosition({ kind: "open", venue: p.venue, asset: p.asset })} />)}
      </> : <div className="empty big-empty"><Ic.wallet size={40} className="muted" />
        <div>No open positions</div><div className="muted small">Open a long or short from any market. Every position shows up here.</div></div>}

      {confirm && (
        <div className="sheet-backdrop" ref={confirmSheet.backRef} onClick={confirmSheet.close}>
          <div className="tsheet confirm" ref={confirmSheet.sheetRef} onClick={e => e.stopPropagation()}>
            <button className="grabber top" onClick={confirmSheet.close} aria-label="Close" />
            <h2>Close all {positions.length} positions?</h2>
            <p className="muted">Each one closes at market on its exchange, one after another. Unrealized PnL of <b className={t.upnl >= 0 ? "up" : "down"}>{signedUsd(t.upnl)}</b> becomes realized; the collateral stays on each exchange as free balance.</p>
            <div className="cta static">
              <button className="cta-ghost" onClick={confirmSheet.close}>Cancel</button>
              <button className="cta-short" onClick={() => { setConfirm(false); onCloseAll(rows); }}>Close all</button>
            </div>
          </div>
        </div>)}
    </div>
  );
}

function ClosedTab({ h, onPosition }: { h: History | null; onPosition: (t: SheetTarget) => void }) {
  if (!h) return <div className="empty">Loading…</div>;
  if (!h.closed.length) return <div className="empty big-empty"><Ic.history size={40} className="muted" />
    <div>No closed positions yet</div><div className="muted small">When you close a position, its result after fees shows up here.</div></div>;
  const pnl = h.closed.reduce((s, c) => s + c.pnl, 0), fees = h.closed.reduce((s, c) => s + c.fees, 0);
  const wins = h.closed.filter(c => c.pnl > 0).length;
  return <>
    <div className="pos-hero">
      <div className="muted">Realized PnL</div>
      <div className={`pos-pnl ${pnl >= 0 ? "up" : "down"}`}>{signedUsd(pnl)}</div>
      <div className="pf-stats three">
        <div><span>Closed</span><b>{h.closed.length}</b></div>
        <div><span>Win rate</span><b>{Math.round(wins / h.closed.length * 100)}%</b></div>
        <div><span>Fees paid</span><b>{usd(fees, fees < 1 ? 3 : 2)}</b></div>
      </div>
    </div>
    <div className="sortbar"><span className="muted">After fees · funding not included</span></div>
    {h.closed.map(c => <ClosedRow key={`${c.venue}${c.asset}${c.closed_at}`} c={c} onOpen={() => onPosition({ kind: "closed", c })} />)}
  </>;
}
