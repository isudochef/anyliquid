import { useEffect, useState } from "react";
import { api, type Config, type Move, type Order, type Portfolio } from "../api";
import { eta, usd } from "../format";
import { VenueIcon } from "./Icons";

const label = (s: string, pf: Portfolio | null) =>
  s === "cash" ? "Cash" : s === "external" ? "Deposit" : pf?.venues[s]?.name ?? s;

export function UnderTheHood({ pf, cfg, tick, onWithdraw }:
  { pf: Portfolio | null; cfg: Config; tick: number; onWithdraw: (venue: string) => void }) {
  const [act, setAct] = useState<{ moves: Move[]; orders: Order[] } | null>(null);
  useEffect(() => { api("/activity").then(setAct).catch(() => {}); }, [tick, pf?.equity]);
  return (
    <div className="hood">
      <p className="muted small">What the single balance hides: one siloed account per venue. Collateral on one venue cannot margin another, so the router moves free cash just in time.</p>
      <div className="venue-cards">
        {cfg.venues.map(v => {
          const s = pf?.venues[v.id];
          const first = v.rails?.first, repeat = v.rails?.repeat;
          return (
            <div key={v.id} className="vcard">
              <div className="vcard-head"><VenueIcon venue={v.id} size={18} /><b>{v.name}</b>
                <span className={`status ${s?.status}`}>{s?.status === "ready" ? "active" : s?.status === "funded" ? "funded" : "not opened"}</span></div>
              <div className="kv"><span>Equity</span><b>{usd(s?.equity)}</b></div>
              <div className="kv"><span>Free</span><b>{usd(s?.free)}</b></div>
              <div className="kv muted small"><span>Settles in</span><span>{v.settle} on {v.chain}</span></div>
              <div className="kv muted small"><span>Funding time</span><span>{first && eta(first.eta_s)}{repeat && first && repeat.eta_s !== first.eta_s ? ` first, ${eta(repeat.eta_s)} after` : ""}</span></div>
              {cfg.mode === "live" && !v.live && <div className="muted small">Not enabled for live trading</div>}
              {s && s.free > 1.5 && <button className="btn small" onClick={() => onWithdraw(v.id)}>Sweep {usd(s.free)} to cash</button>}
            </div>);
        })}
      </div>
      <h3>Money movements</h3>
      <div className="table-wrap"><table className="moves">
        <thead><tr><th>When</th><th>From → To</th><th>Amount</th><th>Fee</th><th>Rail</th><th /></tr></thead>
        <tbody>{act?.moves.map(m => (
          <tr key={m.id}><td className="muted">{new Date(m.created_at * 1000).toLocaleTimeString()}</td>
            <td>{label(m.src, pf)} → {label(m.dst, pf)}</td><td>{usd(m.amount)}</td><td>{usd(m.fee, 3)}</td>
            <td className="muted small">{m.rail}</td><td className={`status ${m.status}`}>{m.status}</td></tr>))}</tbody>
      </table>{!act?.moves.length && <div className="empty">No movements yet.</div>}</div>
      <h3>Orders</h3>
      <div className="table-wrap"><table className="moves">
        <thead><tr><th>When</th><th>Order</th><th>Notional</th><th>Venue fee</th><th>App fee</th><th /></tr></thead>
        <tbody>{act?.orders.map(o => (
          <tr key={o.id}><td className="muted">{new Date(o.created_at * 1000).toLocaleTimeString()}</td>
            <td>{o.reduce_only ? "Close" : o.side === "buy" ? "Buy" : "Sell"} {o.asset} on {o.venue}</td>
            <td>{usd(o.notional)}</td><td>{usd(o.fee, 3)}</td><td>{usd(o.builder_fee, 3)}</td>
            <td className={`status ${o.status}`} title={o.error ?? ""}>{o.status}</td></tr>))}</tbody>
      </table>{!act?.orders.length && <div className="empty">No orders yet.</div>}</div>
    </div>
  );
}
