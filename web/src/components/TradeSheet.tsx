import { useEffect, useRef, useState } from "react";
import { api, type Config, type Job, type Quote, type Route } from "../api";
import { compact, eta, px, usd } from "../format";
import { AssetAvatar, Ic, VenueIcon } from "./Icons";
import type { Tradable } from "./Home";
import { useSheet } from "./ui";
import { checkLevels, levelsText, TpslSheet, type Levels } from "./Tpsl";

const allIn = (r: Route) => r.total_cost + r.price_diff;
const LEVS = [1, 2, 3, 5, 10, 20, 25, 40, 50];

/** Drag the knob to the end to confirm. */
function SlideToConfirm({ label, ready, side, onConfirm }:
  { label: string; ready: boolean; side: "buy" | "sell"; onConfirm: () => void }) {
  const track = useRef<HTMLDivElement>(null);
  const [x, setX] = useState(0);
  const drag = useRef<{ start: number; max: number } | null>(null);
  useEffect(() => { if (!ready) setX(0); }, [ready]);
  const down = (e: React.PointerEvent) => {
    if (!ready || !track.current) return;
    (e.target as Element).setPointerCapture(e.pointerId);
    drag.current = { start: e.clientX - x, max: track.current.clientWidth - 72 };
  };
  const move = (e: React.PointerEvent) => {
    if (!drag.current) return;
    setX(Math.max(0, Math.min(drag.current.max, e.clientX - drag.current.start)));
  };
  const up = () => {
    if (!drag.current) return;
    const done = x >= drag.current.max * 0.9;
    drag.current = null;
    if (done) { setX(track.current ? track.current.clientWidth - 72 : x); onConfirm(); setTimeout(() => setX(0), 600); }
    else setX(0);
  };
  return (
    <div ref={track} className={`slide ${ready ? `ready ${side}` : ""}`}>
      <span className="slide-label" style={{ opacity: ready ? Math.max(0.15, 1 - x / 200) : 1 }}>{label}</span>
      <button className="slide-knob" style={{ transform: `translateX(${x}px)`, transition: drag.current ? "none" : "transform .25s" }}
        onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up}
        onKeyDown={e => { if (ready && (e.key === "Enter" || e.key === " ")) onConfirm(); }}
        aria-label={label} disabled={!ready}><Ic.chevrons size={26} /></button>
    </div>
  );
}

export function TradeSheet({ m, side, cfg, available, oi, live, onJob, onClose, onDeposit }:
  { m: Tradable; side: "buy" | "sell"; cfg: Config; available: number; oi: number | null; live: number;
    onJob: (j: Job) => void; onClose: () => void; onDeposit: () => void }) {
  const sheet = useSheet(onClose);
  const maxLev = Math.max(1, Math.floor(m.lev));
  const [size, setSize] = useState("0");
  const [lev, setLev] = useState(Math.min(10, maxLev));
  const [venue, setVenue] = useState<string | null>(null);
  const [panel, setPanel] = useState<"lev" | "venue" | null>(null);
  const [quote, setQuote] = useState<Quote | null>(null);
  const [qErr, setQErr] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [lv, setLv] = useState<Levels>({ tp: null, sl: null });     // take profit / stop loss
  const [tpslOpen, setTpslOpen] = useState(false);
  const wantTpsl = lv.tp != null || lv.sl != null;
  const n = parseFloat(size) || 0;
  const margin = n / lev;
  const cap = cfg.mode === "live" && cfg.max_trade_usd ? cfg.max_trade_usd : Infinity;
  const maxSize = Math.max(0, Math.min(available * lev, cap));
  const pctOf = maxSize > 0 ? Math.min(100, (n / maxSize) * 100) : 0;
  const verb = side === "buy" ? "Long" : "Short";

  useEffect(() => {
    if (n <= 0) { setQuote(null); setQErr(null); return; }
    let on = true;
    const get = () => api<Quote>("/quote", { asset: m.asset, side, margin, leverage: lev, tpsl: wantTpsl })
      .then(q => { if (on) { setQuote(q); setQErr(null); } }).catch(e => on && setQErr(e.message));
    const t = setTimeout(get, 200), r = setInterval(get, 10000);
    return () => { on = false; clearTimeout(t); clearInterval(r); };
  }, [m.asset, side, n, lev, wantTpsl]);

  const chosen = quote?.routes.find(r => r.venue === (venue ?? quote.best)) ?? null;
  const entry = chosen?.price ?? live;
  const liq = n > 0 ? entry * (side === "buy" ? 1 - 0.9 / lev : 1 + 0.9 / lev) : null;
  const shownVenue = chosen?.venue ?? venue;

  const key = (k: string) => {
    setSize(s => {
      if (k === "del") return s.length > 1 ? s.slice(0, -1) : "0";
      if (k === ".") return s.includes(".") ? s : s + ".";
      if (s.includes(".") && s.split(".")[1].length >= 2) return s;
      const next = s === "0" ? k : s + k;
      return parseFloat(next) > 1e7 ? s : next;
    });
  };
  const setPct = (p: number) => setSize(p <= 0 ? "0" : String(Math.floor(maxSize * p) / 100));

  let label = "Enter position size", ready = false;
  if (n > 0) {
    if (n > cap) label = `Max ${usd(cap, 0)} per order`;
    else if (margin > available + 1e-9) label = "Not enough cash";
    else if (qErr) label = "Can't get a price";
    else if (!quote) label = "Finding best price…";
    else if (!chosen?.feasible) label = chosen?.reason ? "No exchange can take this" : "Not available";
    else if (wantTpsl && checkLevels(side === "buy" ? "long" : "short", live, lv, liq)) label = "Check TP / SL";
    else if (sending) label = "Sending…";
    else { label = `Slide to ${verb} ${usd(n, n < 100 ? 2 : 0)}`; ready = true; }
  }
  const submit = async () => {
    setSending(true);
    try { onJob(await api<Job>("/trade", { asset: m.asset, side, margin, leverage: lev, venue: chosen?.venue,
      tp: lv.tp, sl: lv.sl })); onClose(); }
    catch (e: any) { setQErr(e.message); }
    finally { setSending(false); }
  };

  return (
    <div className="sheet-backdrop" ref={sheet.backRef} onClick={sheet.close}>
      <div className="tsheet" ref={sheet.sheetRef} onClick={e => e.stopPropagation()}>
        <button className="grabber top" onClick={sheet.close} aria-label="Close" />
        <header className="ts-head">
          <AssetAvatar asset={m.asset} venues={m.tradable} size={52} />
          <div>
            <div className="arow-name"><b>{m.asset}</b><span className={`side-chip ${side === "buy" ? "long" : "short"}`}>{verb}</span></div>
            <div className="muted">{oi ? `${compact(oi)} OI` : `${m.tradable.length} exchanges`}</div>
          </div>
          <div className="ts-right">
            <b className={side === "buy" ? "up" : "down"}>{px(entry)}</b>
            <button className="link-btn" onClick={() => setPanel(p => p === "venue" ? null : "venue")}>
              {shownVenue ? <><VenueIcon venue={shownVenue} size={16} /> {cfg.venues.find(v => v.id === shownVenue)?.name ?? shownVenue}</>
                : "Best exchange"}
              <Ic.updown size={16} /></button>
          </div>
        </header>

        {panel === "venue" && (
          <div className="pop">
            <div className="pop-title">{n > 0 ? <>Where to trade <span>Total cost · fees + price</span></> : "Where to trade (enter a size to compare)"}</div>
            {(quote?.routes ?? m.tradable.map(v => ({ venue: v, venue_name: cfg.venues.find(x => x.id === v)?.name ?? v } as Route)))
              .filter(r => r.reason !== "paper-only in this build").map(r => (
              <button key={r.venue} className={`pop-row ${r.venue === shownVenue ? "on" : ""}`} disabled={quote ? !r.feasible : false}
                onClick={() => { setVenue(r.venue === quote?.best ? null : r.venue); setPanel(null); }}>
                <VenueIcon venue={r.venue} size={22} />
                <span className="grow">{r.venue_name}{r.venue === quote?.best && <span className="best">Best</span>}
                  {r.tags?.includes("invite-code") && <span className="muted small">invite code</span>}</span>
                {quote && (r.feasible
                  ? <span className="muted small"><b className="pop-cost">{usd(allIn(r), allIn(r) < 1 ? 3 : 2)}</b> · {eta(r.eta_s)}</span>
                  : <span className="muted small reason">{r.reason}</span>)}
              </button>))}
          </div>)}

        <div className="ts-amount">
          <div className="muted">Enter position size</div>
          <div className={`amt ${n > 0 ? "" : "zero"}`}>${size}</div>
          <button className="link-btn big" onClick={() => setPanel(p => p === "lev" ? null : "lev")}>{lev}x leverage <Ic.updown size={18} /></button>
        </div>

        {panel === "lev" && (
          <div className="pop lev-pop">
            <div className="lev-chips">{LEVS.filter(l => l <= maxLev).concat(LEVS.includes(maxLev) ? [] : [maxLev]).map(l =>
              <button key={l} className={l === lev ? "on" : ""} onClick={() => { setLev(l); setPanel(null); }}>{l}x</button>)}</div>
            <input type="range" min={1} max={maxLev} value={lev} onChange={e => setLev(+e.target.value)} />
            <div className="muted small">Higher leverage: bigger position for the same cash, and liquidation closer to the entry price.</div>
          </div>)}

        <div className="ts-info">
          <div><span>Liquidation price <Ic.info size={14} /></span><b>{liq ? `≈ ${px(liq)}` : "—"}</b></div>
          <div className="r"><span>Fees</span><b>{chosen?.feasible ? usd(chosen.total_cost, chosen.total_cost < 1 ? 3 : 2) : "—"}</b></div>
        </div>
        {(qErr || (n > 0 && chosen && !chosen.feasible)) && <div className="ts-warn">{qErr ?? chosen?.reason}</div>}

        <div className="pct-track">
          <input type="range" min={0} max={100} step={1} value={pctOf} onChange={e => setPct(+e.target.value)} aria-label="Share of available cash" />
          <div className="pct-dots"><i /><i /><i /></div>
        </div>
        <div className="ts-sub">
          <span>{usd(margin)} margin</span>
          <button className="link-btn muted" onClick={onDeposit}>{usd(available)} available <Ic.plus size={18} /></button>
        </div>

        <div className="keypad">
          {["1", "2", "3", "4", "5", "6", "7", "8", "9", ".", "0", "del"].map(k =>
            <button key={k} onClick={() => key(k)} aria-label={k === "del" ? "Delete" : k}>
              {k === "del" ? <Ic.backspace size={34} /> : k}</button>)}
        </div>

        <div className="ts-type"><span className="link-btn">Market</span>
          <button className={`tpsl-btn ${wantTpsl ? "on" : ""}`} onClick={() => setTpslOpen(true)}>
            {levelsText(lv) ?? "+ TP / SL"}</button>
          {cfg.mode === "live" && cfg.max_trade_usd ? <span className="muted small">Max {usd(cfg.max_trade_usd, 0)} per order</span> : null}</div>
        <SlideToConfirm label={label} ready={ready} side={side} onConfirm={submit} />
      </div>
      {tpslOpen && <div onClick={e => e.stopPropagation()}>{/* taps here must not close the trade screen */}
        <TpslSheet side={side === "buy" ? "long" : "short"} entry={entry} mark={live} lev={lev}
          qty={n > 0 && entry ? n / entry : 0} liq={liq}
          venueName={shownVenue ? cfg.venues.find(v => v.id === shownVenue)?.name : undefined}
          initial={lv} onClose={() => setTpslOpen(false)}
          onSave={l => { setLv(l); setTpslOpen(false); }} /></div>}
    </div>
  );
}
