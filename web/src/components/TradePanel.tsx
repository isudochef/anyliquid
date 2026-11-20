import { useEffect, useState } from "react";
import { api, type AssetRow, type Config, type Job, type Quote, type Route } from "../api";
import { eta, pct, price, usd } from "../format";
import { VenueLive } from "./LiveMarket";
import { AssetIcon, VenueIcon } from "./Icons";

// One number the user can compare: everything they pay to get this position
// on this venue (trading + transfer fees), plus how much worse its fill price
// is than the best venue's.
const allIn = (r: Route) => r.total_cost + r.price_diff;

function fundingNote(r: Route) {
  if (!r.rail) return null;
  const parts = [];
  if (r.needs_onboarding) parts.push("first trade here");
  if (r.sources?.length) parts.push(`uses ${r.sources.map(s => `${usd(s.receive)} from ${s.name}`).join(", ")}`);
  return parts.length ? parts.join(" · ") : null;
}

export function TradePanel({ asset, cash, onJob, busy, cfg }:
  { asset: AssetRow | null; cash: number; onJob: (j: Job) => void; busy: boolean; cfg: Config }) {
  const [side, setSide] = useState<"buy" | "sell">("buy");
  const [margin, setMargin] = useState("50");
  const [lev, setLev] = useState(5);
  const [quote, setQuote] = useState<Quote | null>(null);
  const [qErr, setQErr] = useState<string | null>(null);
  const [venue, setVenue] = useState<string | null>(null);   // user override; null = best
  const [showOthers, setShowOthers] = useState(false);
  const maxLev = Math.min(50, Math.floor(asset?.max_leverage ?? 10));
  const m = parseFloat(margin) || 0;

  useEffect(() => { setVenue(null); setShowOthers(false); setLev(l => Math.min(l, maxLev)); }, [asset?.asset]);
  useEffect(() => {
    if (!asset || m <= 0) { setQuote(null); return; }
    let live = true;
    const get = () => api<Quote>("/quote", { asset: asset.asset, side, margin: m, leverage: lev })
      .then(q => { if (live) { setQuote(q); setQErr(null); } })
      .catch(e => live && setQErr(e.message));
    const t = setTimeout(get, 300);
    const refresh = setInterval(get, 10000);
    return () => { live = false; clearTimeout(t); clearInterval(refresh); };
  }, [asset?.asset, side, m, lev, cash > 0]);

  if (!asset) return <div className="panel trade"><div className="empty">Pick a market</div></div>;

  const best = quote?.routes.find(r => r.venue === quote.best) ?? null;
  const chosen = quote?.routes.find(r => r.venue === (venue ?? quote.best)) ?? null;
  const picked = !!venue && venue !== quote?.best;
  const feasible = quote?.routes.filter(r => r.feasible) ?? [];
  const runnerUp = feasible.find(r => r.venue !== best?.venue);
  const saves = best && runnerUp ? allIn(runnerUp) - allIn(best) : 0;
  const verb = side === "buy" ? "Long" : "Short";
  const submit = async () => onJob(await api<Job>("/trade",
    { asset: asset.asset, side, margin: m, leverage: lev, venue: chosen?.venue }));

  return (
    <div className="panel trade">
      <div className="trade-head">
        <div><h2><AssetIcon asset={asset.asset} size={28} />{asset.asset}</h2>
          <div className="muted">{price(asset.price)} <span className={(asset.change_24h ?? 0) >= 0 ? "pos" : "neg"}>{pct(asset.change_24h)}</span></div></div>
      </div>

      <div className="seg big">
        <button className={side === "buy" ? "on long" : ""} onClick={() => setSide("buy")}>Long</button>
        <button className={side === "sell" ? "on short" : ""} onClick={() => setSide("sell")}>Short</button>
      </div>

      <div className="form-row">
        <label>Amount <span className="muted">(cash {usd(cash)})</span></label>
        <div className="amount"><span>$</span><input inputMode="decimal" value={margin} onChange={e => setMargin(e.target.value.replace(/[^0-9.]/g, ""))} />
          {[25, 50, 100].map(v => <button key={v} className="chip" onClick={() => setMargin(String(v))}>${v}</button>)}
          <button className="chip" onClick={() => setMargin(String(Math.floor(cash * 0.95)))}>Max</button></div>
      </div>
      <div className="form-row">
        <label>Leverage <b>{lev}x</b> <span className="muted">· position {usd(m * lev, 0)}</span></label>
        <input type="range" min={1} max={maxLev} value={lev} onChange={e => setLev(+e.target.value)} />
      </div>

      {qErr && <div className="error">{qErr}</div>}
      {quote && (chosen ? (
        <div className={`pick ${chosen.feasible ? "" : "bad"}`}>
          <div className="pick-head">
            <VenueIcon venue={chosen.venue} size={20} />
            <b>{chosen.venue_name}</b>
            {picked ? <span className="tag">your pick</span>
              : <span className="tag good">{feasible.length > 1 ? `best of ${feasible.length} venues` : "only venue"}</span>}
            {chosen.tags.includes("existing-position") && <span className="tag">adds to your position</span>}
            {picked && <button className="link small push" onClick={() => setVenue(null)}>Use best</button>}
          </div>
          {chosen.feasible ? (
            <div className="pick-grid">
              <div><span>Price</span><b>{price(chosen.price)}</b></div>
              <div><span>Fees</span><b>{usd(chosen.total_cost, chosen.total_cost < 1 ? 3 : 2)}</b></div>
              <div><span>Ready</span><b>{eta(chosen.eta_s)}</b></div>
            </div>
          ) : <div className="muted small">{chosen.reason}</div>}
          {chosen.feasible && !picked && saves > 0.0005 && runnerUp &&
            <div className="small muted">Saves {usd(saves, saves < 1 ? 3 : 2)} vs {runnerUp.venue_name}</div>}
          {chosen.feasible && picked && best &&
            <div className="small muted">Costs {usd(allIn(chosen) - allIn(best), 3)} more than {best.venue_name}</div>}
          {chosen.feasible && fundingNote(chosen) && <div className="small muted">{fundingNote(chosen)}</div>}
        </div>
      ) : <div className="pick bad">{quote.routes.some(r => r.tags.includes("insufficient-cash"))
          ? `Not enough cash to trade ${asset.asset} at this size.`
          : "No venue can take this order at this size and leverage."}</div>)}

      <button className={`btn big ${side === "buy" ? "long" : "short"}`} disabled={busy || !chosen?.feasible} onClick={submit}>
        {busy ? "Working…" : `${verb} ${asset.asset} · ${usd(m * lev, 0)}`}
      </button>

      {quote && quote.routes.length > 1 && (
        <>
          <button className="link others" onClick={() => setShowOthers(s => !s)}>
            {showOthers ? "Hide other venues" : `Other venues (${quote.routes.length - 1})`}</button>
          {showOthers && (
            <div className="vlist">{quote.routes.filter(r => r.venue !== quote.best).map(r => (
              <button key={r.venue} className={`vrow ${r.venue === venue ? "on" : ""}`} disabled={!r.feasible}
                onClick={() => setVenue(r.venue === venue ? null : r.venue)}>
                <VenueIcon venue={r.venue} size={18} />
                <span className="vname">{r.venue_name}</span>
                {r.feasible ? <>
                  <span className="mono">{price(r.price)}</span>
                  <span className="mono muted">{(d => (d >= 0 ? "+" : "−") + usd(Math.abs(d), 3))(allIn(r) - (best ? allIn(best) : 0))}</span>
                  <span className="muted">{eta(r.eta_s)}</span>
                </> : <span className="muted small vreason">{r.reason}</span>}
              </button>))}
            </div>)}
        </>
      )}

      {picked && chosen && <VenueLive asset={asset.asset} venue={chosen.venue} cfg={cfg} />}
      {cfg.mode === "live" && cfg.max_trade_usd && <div className="hint">Live mode: orders capped at {usd(cfg.max_trade_usd, 0)} position size.</div>}
    </div>
  );
}
