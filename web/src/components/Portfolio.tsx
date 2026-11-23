import { useState } from "react";
import type { Config, Portfolio as Pf } from "../api";
import { signedUsd, usd } from "../format";
import { Balance } from "./Home";
import { Ic } from "./Icons";
import { UnderTheHood } from "./UnderTheHood";

export function Portfolio({ pf, cfg, tick, busy, onPositions, onSweep, onWithdraw }:
  { pf: Pf | null; cfg: Config; tick: number; busy: boolean; onPositions: () => void;
    onSweep: () => void; onWithdraw: (v: string) => void }) {
  const [hood, setHood] = useState(false);
  const free = pf ? Object.values(pf.venues).reduce((s, v) => s + (v.exists ? v.free : 0), 0) : 0;
  const sweepable = pf ? Object.values(pf.venues).reduce((s, v) => s + Math.max(0, v.free - 1.5), 0) : 0;
  return (
    <div className="screen">
      <header className="page-head"><h1>Portfolio</h1></header>
      <div className="pf-hero">
        <div className="muted">Total value</div>
        <div className="pf-total"><Balance value={pf?.equity} /></div>
        {pf && pf.upnl !== 0 && <div className={pf.upnl >= 0 ? "up" : "down"}>{signedUsd(pf.upnl)} unrealized</div>}
      </div>
      <div className="pf-stats">
        <div><span>Cash</span><b>{usd(pf?.cash)}</b></div>
        <div><span>On exchanges</span><b>{usd(pf?.venue_equity)}</b>{free > 0.005 && <em>{usd(free)} free</em>}</div>
        {pf && pf.in_transit > 0.005 && <div><span>In transit</span><b className="warn">{usd(pf.in_transit)}</b></div>}
      </div>
      {sweepable > 0 && <button className="wide-btn" disabled={busy} onClick={onSweep}>Move {usd(sweepable)} free collateral back to cash</button>}

      <button className="link-card" onClick={onPositions}>
        <div><b>Open positions</b><div className="muted">{pf?.positions.length
          ? `${pf.positions.length} open · ${usd(pf.positions.reduce((s, p) => s + p.notional, 0))} value` : "None yet"}</div></div>
        {!!pf?.positions.length && <b className={pf.upnl >= 0 ? "up" : "down"}>{signedUsd(pf.upnl)}</b>}
        <Ic.back size={20} className="muted flip" />
      </button>

      <button className="sec sec-btn" onClick={() => setHood(h => !h)}>Exchange accounts <Ic.updown size={16} /></button>
      {hood && <UnderTheHood pf={pf} cfg={cfg} tick={tick} onWithdraw={onWithdraw} />}
    </div>
  );
}
