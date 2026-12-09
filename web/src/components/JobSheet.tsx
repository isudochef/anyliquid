// Progress for a trade / close / withdrawal: one bottom sheet, one plain status
// line while it works, a big result when it's done. The step-by-step log is
// one tap away under "Details".
import { useEffect, useState } from "react";
import { api, type Action, type Config, type Job } from "../api";
import { px, signedUsd, usd } from "../format";
import { AssetAvatar, Ic, VenueIcon } from "./Icons";
import { Button, Spinner, useSheet } from "./ui";
import { track } from "../analytics";

export function JobSheet({ job, cfg, onDismiss }: { job: Job; cfg: Config; onDismiss: () => void }) {
  const [details, setDetails] = useState(false);
  const [mini, setMini] = useState(false);       // tucked into a bar while it runs
  const [, tick] = useState(0);
  useEffect(() => { const t = setInterval(() => tick(x => x + 1), 1000); return () => clearInterval(t); }, []);
  const p = job.params ?? {}, r = job.result ?? {};
  const venue = (id?: string) => cfg.venues.find(v => v.id === id)?.name ?? id ?? "";
  const done = job.status === "done", failed = job.status === "failed";
  const running = job.steps.find(s => s.status === "running");
  const asset: string | undefined = p.asset;
  const sideWord = p.side === "buy" ? "Long" : p.side === "sell" ? "Short" : r.side === "long" ? "Long" : r.side === "short" ? "Short" : "";

  let title = "", sub: React.ReactNode = null;
  const onVenue = (id?: string) => id ? <span className="job-venue">on <VenueIcon venue={id} size={18} /> {venue(id)}</span> : null;
  if (job.kind === "trade") {
    const lev = p.leverage ? `${Math.round(p.leverage)}x ` : "";
    title = done ? `${sideWord} ${asset} opened` : failed ? "Order didn't go through"
      : `Opening ${lev}${sideWord.toLowerCase()} ${asset}`;
    if (done) sub = <>{usd(r.notional)} at {px(r.avg_px)} · {Math.round(p.leverage)}x {onVenue(r.venue ?? p.venue)}
      {(p.tp || p.sl) && !r.tpsl_error && <span className="job-tpsl">{[p.tp && `TP ${px(p.tp)}`, p.sl && `SL ${px(p.sl)}`].filter(Boolean).join(" · ")}</span>}
      {r.tpsl_error && <span className="job-tpsl warn">Position is open, but TP / SL wasn't set: {r.tpsl_error}. Add it from the position.</span>}</>;
    else sub = onVenue(p.venue);
  } else if (job.kind === "tpsl") {
    const removing = !p.tp && !p.sl;
    title = done ? (removing ? "TP / SL removed" : "TP / SL set") : failed ? "TP / SL not saved"
      : removing ? "Removing TP / SL" : "Setting TP / SL";
    sub = done && !removing ? <>{asset} · {[p.tp && `TP ${px(p.tp)}`, p.sl && `SL ${px(p.sl)}`].filter(Boolean).join(" · ")} {onVenue(p.venue)}</>
      : onVenue(p.venue);
  } else if (job.kind === "close") {
    title = done ? `${asset} closed` : failed ? "Couldn't close" : `Closing ${asset}`;
    sub = done ? <>{r.size ? `${usd(r.notional ?? r.size * r.avg_px)} at ${px(r.avg_px)} ` : ""}{onVenue(r.venue ?? p.venue)}</>
      : onVenue(p.venue);
  } else {
    title = done ? "Back in your cash" : failed ? "Transfer didn't finish" : "Moving money to cash";
    // which exchanges: the request names one, otherwise the steps list them
    const ids = p.venue ? [p.venue as string] : [...new Set(job.steps.map(s => s.id.replace(/^withdraw_/, "").replace(/_wallet$/, "")))];
    if (!done && ids.length === 1) sub = <span className="job-venue">from <VenueIcon venue={ids[0]} size={18} /> {venue(ids[0])}</span>;
    else if (!done && ids.length > 1) sub = <span className="job-venue">from {ids.map(v => <VenueIcon key={v} venue={v} size={18} />)} {ids.length} exchanges</span>;
  }
  const moved: { venue: string; received: number; fee: number; parked?: boolean }[] =
    job.kind === "withdraw" && done ? r.moved ?? [] : [];
  const notMoved: string[] = job.kind === "withdraw" && done ? r.failed ?? [] : [];
  const asking = job.status === "action_required" && job.action?.kind === "input" ? job.action : null;
  const status = job.status === "action_required" ? "Confirming with your wallet…"
    : running ? plain(running.label, running.detail) : job.steps.length ? "Finishing up…" : "Finding the best price…";

  useEffect(() => {
    if (!done) return;
    const t = setTimeout(onDismiss, 8000); return () => clearTimeout(t);
  }, [done]);
  // come back up when it needs the user or has an outcome
  useEffect(() => { if (asking || done || failed) setMini(false); }, [!!asking, done, failed]);

  // swipe: down on the sheet tucks it away, up on the bar brings it back
  const [y0, setY0] = useState<number | null>(null);
  const swipe = (dir: "up" | "down", act: () => void) => ({
    onTouchStart: (e: React.TouchEvent) => setY0(e.touches[0].clientY),
    onTouchEnd: (e: React.TouchEvent) => {
      if (y0 == null) return;
      const dy = e.changedTouches[0].clientY - y0;
      if ((dir === "down" && dy > 50) || (dir === "up" && dy < -30)) act();
      setY0(null);
    },
  });
  const inFlight = !done && !failed;
  useEffect(() => {                        // analytics: how each job ended (no amounts)
    if (!done && !failed) return;
    const name = job.kind === "trade" ? (done ? "trade_opened" : "trade_failed")
      : job.kind === "close" ? (done ? "position_closed" : "close_failed")
      : job.kind === "tpsl" ? (done ? (p.tp || p.sl ? "tpsl_set" : "tpsl_removed") : "tpsl_failed")
      : done ? "moved_to_cash" : "move_failed";
    track(name, { venue: r.venue ?? p.venue, asset: p.asset, side: p.side,
                  leverage: p.leverage, with_tpsl: job.kind === "trade" ? !!(p.tp || p.sl) : undefined });
  }, [job.status]);
  // pulling the sheet down tucks a running job into the mini bar, or dismisses a finished one
  const sheet = useSheet(inFlight ? () => setMini(true) : onDismiss);

  if (mini && inFlight) return (
    <button className="job-mini" onClick={() => setMini(false)} {...swipe("up", () => setMini(false))}
      aria-label="Show progress">
      <span className="job-mini-art">{asset ? <AssetAvatar asset={asset} venues={[]} size={34} />
        : <span className="cash-ic sm"><Ic.dollar size={18} /></span>}</span>
      <span className="job-mini-text"><b>{title}</b><span className="muted">{status}</span></span>
      <Spinner size={20} />
    </button>
  );

  return (
    <div className="sheet-backdrop soft" ref={sheet.backRef} onClick={sheet.close}>
      <div className="bsheet job" ref={sheet.sheetRef} onClick={e => e.stopPropagation()} role="status">
        <button className="grabber top" onClick={sheet.close} aria-label={inFlight ? "Minimise" : "Close"} />
        <div className="job-art">
          {asset ? <AssetAvatar asset={asset} venues={[]} size={72} /> : <span className="cash-ic lg"><Ic.dollar size={34} /></span>}
          <span className={`job-badge ${done ? "ok" : failed ? "bad" : ""}`}>
            {done ? <Ic.check size={20} /> : failed ? <Ic.close size={18} /> : <Spinner size={22} />}</span>
        </div>
        <h2 className="job-title">{title}</h2>
        {done && job.kind === "close" && r.realized_pnl != null &&
          <div className={`job-big ${r.realized_pnl >= 0 ? "up" : "down"}`}>{signedUsd(r.realized_pnl)}</div>}
        {moved.length > 0 && <div className="job-big up">+{usd(moved.reduce((a, m) => a + m.received, 0))}</div>}
        {sub && <div className="job-sub">{sub}</div>}
        {moved.length > 0 && <div className="job-moved">
          {moved.map((m, i) => (
            <div key={m.venue + i} className="job-moved-row">
              <VenueIcon venue={m.venue} size={22} />
              <span>{m.parked ? `${cfg.venues.find(v => v.id === m.venue)?.chain ?? "Wallet"} wallet` : venue(m.venue)}
                <em className="muted">fee {m.fee < 0.005 ? "<$0.01" : usd(m.fee)}</em></span>
              <b>+{usd(m.received)}</b>
            </div>))}
          {notMoved.map(v => (
            <div key={v + "-x"} className="job-moved-row bad">
              <VenueIcon venue={v} size={22} /><span>{venue(v)}<em className="muted">didn't finish, still there</em></span><b>—</b>
            </div>))}
        </div>}
        {asking ? <InputAsk key={job.id + (asking.error ?? "")} job={job} a={asking} />
          : !done && !failed && <div className="job-status">{status}</div>}
        {failed && <div className="job-err">{friendlyError(job.error)}</div>}

        {(done || failed) && <Button kind={done ? "primary" : "secondary"} onClick={onDismiss}>{done ? "Done" : "Close"}</Button>}
        {job.steps.length > 0 && <button className="link-btn muted details-toggle" onClick={() => setDetails(d => !d)}>
          {details ? "Hide details" : "Details"} <Ic.updown size={16} /></button>}
        {details && (
          <ol className="steps">
            {job.steps.map(s => (
              <li key={s.id} className={s.status}>
                <span className="ic">{s.status === "done" ? <Ic.check size={16} /> : s.status === "failed" ? <Ic.close size={14} />
                  : s.status === "running" ? <Spinner size={14} /> : <i className="dot" />}</span>
                <div><div>{s.label}</div>{s.detail && <div className="muted small">{s.detail}</div>}</div>
              </li>))}
          </ol>)}
      </div>
    </div>
  );
}

/** A job that needs the user to type something (an exchange's invite code). */
function InputAsk({ job, a }: { job: Job; a: Action }) {
  const [v, setV] = useState("");
  const [busy, setBusy] = useState(false);
  const send = async (body: object) => {
    setBusy(true);
    try { await api(`/jobs/${job.id}/action`, body); } catch { setBusy(false); }
  };
  return (
    <form className="job-ask" onSubmit={e => { e.preventDefault(); if (v.trim()) send({ results: { [a.id ?? "value"]: v.trim() } }); }}>
      {a.label && <div className="job-ask-label">{a.label}</div>}
      {a.message && <div className="muted small">{a.message}</div>}
      <input autoFocus value={v} onChange={e => setV(e.target.value)} placeholder={a.placeholder ?? ""}
        autoCapitalize="characters" autoComplete="off" spellCheck={false} disabled={busy} />
      {a.error && <div className="job-err small">{a.error}</div>}
      <Button kind="primary" disabled={busy || !v.trim()}>{busy ? "Checking…" : "Continue"}</Button>
      <button type="button" className="link-btn muted" disabled={busy}
        onClick={() => send({ error: "cancelled: no invite code" })}>Cancel</button>
    </form>
  );
}

/** Server step label + detail -> one short line for people. */
function plain(label: string, detail?: string | null): string {
  const eta = detail?.match(/~(\d+)s/)?.[1];
  const wait = eta ? ` · about ${+eta > 90 ? `${Math.round(+eta / 60)} min` : `${eta}s`}` : "";
  const ex = label.match(/on ([A-Z][A-Za-z]+)/)?.[1];
  if (/^Preparing your account/.test(label)) return `Moving your cash to ${ex}${wait}`;
  if (/^Enabling trading|^Allow/.test(label)) return `Setting up ${ex ?? "the exchange"} (one time)`;
  if (/^(Long|Short) /.test(label)) return `Placing your order on ${ex}`;
  if (/^Close /.test(label)) return `Closing on ${ex}`;
  if (/take profit \/ stop loss/.test(label)) return label.replace("take profit / stop loss", "TP / SL");
  return label + wait;
}

/** An exchange's raw reply -> its message only: JSON pulled apart, wallet
 *  addresses and ids removed, kept short. */
function tidy(raw: string): string {
  let m = raw.replace(/^order rejected: \w+\s*/, "");
  const j = m.match(/\{.*\}/s);
  if (j) {
    try {
      const o = JSON.parse(j[0]);
      const msg = o.error ?? o.msg ?? o.message ?? o.reason;
      if (typeof msg === "string") m = msg;
    } catch { /* not JSON: keep the text */ }
  }
  m = m.replace(/\b0x[0-9a-fA-F]{16,}\b/g, "")                 // EVM addresses / hashes
       .replace(/\b[1-9A-HJ-NP-Za-km-z]{32,44}\b/g, "")        // Solana addresses
       .replace(/\s+(for|of|to|on|by)\s*(:|$)/g, "$2").replace(/\s{2,}/g, " ").trim();
  return m.length > 140 ? m.slice(0, 137) + "…" : m;
}

function friendlyError(e: string | null): string {
  const m = e ?? "";
  if (/too low|too small|below.*min|minimum|min(imum)? (order|notional|amount)/i.test(m))
    return "Order too small for this exchange (it has a minimum order size). Try a bigger size. Your money stays on the exchange for your next trade.";
  if (/insufficient|not enough|margin/i.test(m)) return "Not enough money on the exchange for this order. Try a smaller size.";
  if (/region|not available/i.test(m)) return "This exchange isn't available right now. Try another exchange.";
  if (/invite code/i.test(m)) return m.replace(/^wallet: cancelled: no invite code$/, "This exchange needs an invite code to trade. No money moved.");
  if (/rejected|denied|user rejected/i.test(m)) return m.includes("wallet") ? "You cancelled it in your wallet." : `The exchange rejected the order: ${tidy(m)}`;
  if (/restart|lost track/i.test(m)) return "We lost track of this one. Your money is safe; check your positions.";
  return m ? tidy(m) : "Something went wrong. Your money is safe.";
}
