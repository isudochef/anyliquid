// Take profit / stop loss editor, shared by the trade screen (before opening)
// and an open position. The levels become the exchange's own trigger orders
// (server/app/tpsl.py), so they fire even when Anyliquid is offline.
import { useState } from "react";
import { px, signedUsd } from "../format";
import { Button, Sheet } from "./ui";

export type Levels = { tp: number | null; sl: number | null };

/** Same rules as the server (tpsl.validate): a plain-English problem or null. */
export function checkLevels(side: "long" | "short", mark: number, { tp, sl }: Levels, liq?: number | null): string | null {
  const long = side === "long";
  if (tp != null && ((long && tp <= mark) || (!long && tp >= mark)))
    return `Take profit must be ${long ? "above" : "below"} the current price (${px(mark)})`;
  if (sl != null && ((long && sl >= mark) || (!long && sl <= mark)))
    return `Stop loss must be ${long ? "below" : "above"} the current price (${px(mark)})`;
  if (sl != null && liq && ((long && sl <= liq) || (!long && sl >= liq)))
    return `Stop loss is past your liquidation price (${px(liq)}), so it would never fire`;
  return null;
}

const TP_PRESETS = [25, 50, 100];     // % gain on margin (ROE)
const SL_PRESETS = [10, 25, 50];      // % loss on margin

/** Price at which the position is up/down `roe`% of its margin. */
const priceFor = (side: "long" | "short", entry: number, lev: number, roe: number) =>
  entry * (1 + (side === "long" ? 1 : -1) * roe / 100 / lev);

export function TpslSheet({ side, entry, mark, lev, qty, liq, venueName, initial, onSave, onRemove, onClose }:
  { side: "long" | "short"; entry: number; mark: number; lev: number; qty: number; liq?: number | null;
    venueName?: string; initial: Levels; onSave: (l: Levels) => void; onRemove?: () => void; onClose: () => void }) {
  const fmt = (v: number | null) => v == null ? "" : String(+v.toPrecision(6));
  const [tp, setTp] = useState(fmt(initial.tp));
  const [sl, setSl] = useState(fmt(initial.sl));
  const num = (s: string) => { const v = parseFloat(s); return v > 0 ? v : null; };
  const levels = { tp: num(tp), sl: num(sl) };
  const err = checkLevels(side, mark, levels, liq);
  const dir = side === "long" ? 1 : -1;
  const pnl = (target: number | null) => target == null || !qty ? null : (target - entry) * qty * dir;
  const round = (v: number) => String(+v.toPrecision(5));

  const row = (label: string, val: string, set: (s: string) => void, presets: number[], sign: 1 | -1) => {
    const est = pnl(num(val));
    return (
      <div className="tpsl-row">
        <div className="tpsl-head"><b>{label}</b>
          {est != null && <span className={est >= 0 ? "up" : "down"}>{signedUsd(est)}</span>}</div>
        <div className="field-box"><span className="field-prefix">$</span>
          <input inputMode="decimal" placeholder="Price" value={val} aria-label={`${label} price`}
            onChange={e => set(e.target.value.replace(/[^0-9.]/g, ""))} /></div>
        <div className="tpsl-chips">
          {presets.map(r => <button key={r} onClick={() => set(round(priceFor(side, entry, lev, sign * r)))}>
            {sign > 0 ? "+" : "−"}{r}%</button>)}
          {val && <button className="clear" onClick={() => set("")}>Clear</button>}
        </div>
      </div>);
  };

  return (
    <Sheet title="TP / SL" onClose={onClose}
      subtitle={<>Closes your {side} automatically{venueName ? <> on <b>{venueName}</b></> : null}, even if Anyliquid is offline.
        Price now <b>{px(mark)}</b>.</>}>
      {row("Take profit", tp, setTp, TP_PRESETS, 1)}
      {row("Stop loss", sl, setSl, SL_PRESETS, -1)}
      <p className="sheet-fine left">% is your gain or loss on margin at {lev}x. Triggers on the exchange's mark price
        and closes at market, so the fill can differ a little.</p>
      {err && <div className="ts-warn">{err}</div>}
      <Button disabled={!!err} onClick={() => onSave(levels)}>
        {levels.tp == null && levels.sl == null ? "No TP / SL" : "Save"}</Button>
      {onRemove && (initial.tp != null || initial.sl != null) &&
        <button className="link-btn muted details-toggle" onClick={onRemove}>Remove TP / SL</button>}
    </Sheet>
  );
}

/** "TP 110 · SL 90", or null when neither is set. */
export const levelsText = (l: Levels | null | undefined) => !l || (l.tp == null && l.sl == null) ? null
  : [l.tp != null ? `TP ${px(l.tp)}` : null, l.sl != null ? `SL ${px(l.sl)}` : null].filter(Boolean).join(" · ");
