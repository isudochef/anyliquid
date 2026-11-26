import { useEffect, useMemo, useState } from "react";
import { api, type ClosedPosition, type Config, type History, type Order, type Position } from "../api";
import { px, signedUsd, usd } from "../format";
import { AssetAvatar, Ic } from "./Icons";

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

const when = (t: number) => {
  const d = new Date(t * 1000), now = new Date();
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return `Today ${time}`;
  if (d.toDateString() === new Date(now.getTime() - 864e5).toDateString()) return `Yesterday ${time}`;
  return `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
};
const held = (s: number) => s < 3600 ? `${Math.max(1, Math.round(s / 60))}m` : s < 86400 * 2
  ? `${Math.floor(s / 3600)}h ${Math.round(s % 3600 / 60)}m` : `${Math.round(s / 86400)}d`;
const pctOf = (n: number, base: number) => base ? `${n >= 0 ? "+" : ""}${(n / base * 100).toFixed(2)}%` : "";

/** A position that has been closed: what it made after fees. */
function ClosedCard({ c, venueName, onOpen }: { c: ClosedPosition; venueName: string; onOpen: () => void }) {
  const up = c.pnl >= 0;
  return (
    <div className="pcard">
      <button className="pcard-head" onClick={onOpen}>
        <AssetAvatar asset={c.asset} venues={[c.venue]} size={46} />
        <div className="prow-main">
          <div className="arow-name"><b>{c.asset}</b>
            <span className={`side-chip ${c.side}`}>{c.side === "long" ? "Long" : "Short"}</span></div>
          <div className="muted">on {venueName} · {when(c.closed_at)}</div>
        </div>
        <div className="arow-px">
          <b className={up ? "up" : "down"}>{signedUsd(c.pnl)}</b>
          <span className={up ? "up" : "down"}>{pctOf(c.pnl, c.entry_value)}</span>
        </div>
      </button>
      <dl className="pgrid">
        <div><dt>Size</dt><dd>{coins(c.size, c.asset)}</dd></div>
        <div><dt>Position value</dt><dd>{usd(c.entry_value)}</dd></div>
        <div><dt>Entry price</dt><dd>{px(c.entry)}</dd></div>
        <div><dt>Exit price</dt><dd>{px(c.exit)}</dd></div>
        <div><dt>Price PnL</dt><dd className={c.gross_pnl >= 0 ? "up" : "down"}>{signedUsd(c.gross_pnl)}</dd></div>
        <div><dt>Fees</dt><dd>-{usd(c.fees, c.fees < 0.1 ? 3 : 2)}</dd></div>
        <div><dt>Opened</dt><dd>{when(c.opened_at)}</dd></div>
        <div><dt>Held</dt><dd>{held(c.closed_at - c.opened_at)}</dd></div>
      </dl>
    </div>
  );
}

function TradeRow({ o, venueName, onOpen }: { o: Order; venueName: string; onOpen: () => void }) {
  const ok = o.status === "filled";
  const verb = o.reduce_only ? "Close" : o.side === "buy" ? "Buy" : "Sell";
  return (
    <button className={`trow ${ok ? "" : "failed"}`} onClick={onOpen}>
      <AssetAvatar asset={o.asset} venues={[o.venue]} size={38} />
      <div className="prow-main">
        <div className="arow-name"><b>{verb} {o.asset}</b>
          {o.reduce_only ? <span className="side-chip close">Close</span>
            : <span className={`side-chip ${o.side === "buy" ? "long" : "short"}`}>{o.side === "buy" ? "Long" : "Short"}</span>}</div>
        <div className="muted small">{ok ? `${coins(o.size, o.asset)} @ ${px(o.avg_px)}` : (o.error ?? "Rejected").slice(0, 70)}</div>
        <div className="muted small">{venueName} · {when(o.created_at)}</div>
      </div>
      <div className="arow-px">
        {ok ? <b>{usd(o.notional)}</b> : <b className="muted">Failed</b>}
        {ok && o.realized_pnl != null && <span className={o.realized_pnl >= 0 ? "up" : "down"}>{signedUsd(o.realized_pnl)}</span>}
        {ok && <span className="muted small">fee {usd(o.fee + (o.builder_fee || 0), 3)}</span>}
      </div>
    </button>
  );
}

type Sort = "value" | "pnl" | "asset";
type Tab = "open" | "closed" | "history";

export function PositionsScreen({ positions, cfg, busy, onOpen, onClose, onCloseAll, initialTab }:
  { positions: Position[]; cfg: Config; busy: boolean; onOpen: (a: string) => void; initialTab?: string;
    onClose: (p: Position) => void; onCloseAll: (ps: Position[]) => void }) {
  const [sort, setSort] = useState<Sort>("value");
  const [tab, setTab] = useState<Tab>(initialTab === "closed" || initialTab === "history" ? initialTab : "open");
  const [hist, setHist] = useState<History | null>(null);
  useEffect(() => { if (tab !== "open") api<History>("/history").then(setHist).catch(() => {}); },
    [tab, positions.length]);
  const [confirm, setConfirm] = useState(false);
  const name = (v: string) => cfg.venues.find(x => x.id === v)?.name ?? v;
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
        {(["open", "closed", "history"] as Tab[]).map(k => <button key={k} className={tab === k ? "on" : ""} onClick={() => setTab(k)}>
          {{ open: `Open${positions.length ? ` ${positions.length}` : ""}`, closed: "Closed", history: "History" }[k]}</button>)}
      </div>

      {tab === "closed" ? <ClosedTab h={hist} name={name} onOpen={onOpen} />
      : tab === "history" ? <HistoryTab h={hist} name={name} onOpen={onOpen} />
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
        {rows.map(p => <PositionCard key={p.venue + p.asset} p={p} venueName={name(p.venue)} busy={busy}
          onOpen={() => onOpen(p.asset)} onClose={onClose} />)}
      </> : <div className="empty big-empty"><Ic.wallet size={40} className="muted" />
        <div>No open positions</div><div className="muted small">Open a long or short from any market. Every position shows up here.</div></div>}

      {confirm && (
        <div className="sheet-backdrop" onClick={() => setConfirm(false)}>
          <div className="tsheet confirm" onClick={e => e.stopPropagation()}>
            <div className="grabber top" />
            <h2>Close all {positions.length} positions?</h2>
            <p className="muted">Each one closes at market on its exchange, one after another. Unrealized PnL of <b className={t.upnl >= 0 ? "up" : "down"}>{signedUsd(t.upnl)}</b> becomes realized; the collateral stays on each exchange as free balance.</p>
            <div className="cta static">
              <button className="cta-ghost" onClick={() => setConfirm(false)}>Cancel</button>
              <button className="cta-short" onClick={() => { setConfirm(false); onCloseAll(rows); }}>Close all</button>
            </div>
          </div>
        </div>)}
    </div>
  );
}

function ClosedTab({ h, name, onOpen }: { h: History | null; name: (v: string) => string; onOpen: (a: string) => void }) {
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
    {h.closed.map(c => <ClosedCard key={`${c.venue}${c.asset}${c.closed_at}`} c={c} venueName={name(c.venue)} onOpen={() => onOpen(c.asset)} />)}
  </>;
}

function HistoryTab({ h, name, onOpen }: { h: History | null; name: (v: string) => string; onOpen: (a: string) => void }) {
  if (!h) return <div className="empty">Loading…</div>;
  if (!h.trades.length) return <div className="empty big-empty"><Ic.history size={40} className="muted" />
    <div>No trades yet</div><div className="muted small">Every order you place shows up here.</div></div>;
  return <div className="tlist">
    {h.trades.map(o => <TradeRow key={o.id} o={o} venueName={name(o.venue)} onOpen={() => onOpen(o.asset)} />)}
  </div>;
}
