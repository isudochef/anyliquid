import { useEffect, useState } from "react";
import type { Job } from "../api";
import { price, usd } from "../format";

const ICON = { pending: "○", running: "◌", done: "✓", failed: "✕" } as const;

export function JobSheet({ job, onDismiss }: { job: Job; onDismiss: () => void }) {
  const [, tick] = useState(0);
  useEffect(() => { const t = setInterval(() => tick(x => x + 1), 1000); return () => clearInterval(t); }, []);
  const settled = job.status === "done" || job.status === "failed";
  useEffect(() => {
    if (job.status !== "done") return;
    const t = setTimeout(onDismiss, 6000); return () => clearTimeout(t);
  }, [job.status]);
  const title = { trade: "Opening position", close: "Closing position", withdraw: "Moving funds to cash" }[job.kind] ?? job.kind;
  return (
    <div className="sheet" role="status">
      <div className="sheet-head">
        <b>{job.status === "done" ? "Done" : job.status === "failed" ? "Didn't go through" : title}</b>
        {settled && <button className="x" onClick={onDismiss} aria-label="Dismiss">×</button>}
      </div>
      {!job.steps.length && !settled && <div className="muted small">Finding the best route…</div>}
      <ol className="steps">
        {job.steps.map(s => (
          <li key={s.id} className={s.status}>
            <span className="ic">{ICON[s.status]}</span>
            <div><div>{s.label}</div>{s.detail && <div className="muted small">{s.detail}</div>}</div>
          </li>))}
      </ol>
      {job.status === "action_required" && <div className="wallet-ask">Confirming with your wallet…
        <div className="muted small">{job.action?.requests?.map(r => r.label).join(" · ") ?? job.action?.label}</div></div>}
      {job.status === "done" && job.kind === "trade" && job.result &&
        <div className="ok">Filled {usd(job.result.notional)} at {price(job.result.avg_px)} on {job.params.venue}</div>}
      {job.status === "done" && job.kind === "close" && job.result?.realized_pnl != null &&
        <div className={job.result.realized_pnl < 0 ? "error" : "ok"}>Realized {usd(job.result.realized_pnl)}</div>}
      {job.status === "failed" && <div className="error">{job.error}</div>}
    </div>
  );
}
