import { useCallback, useEffect, useRef, useState } from "react";
import { api, type AssetRow, type Config, type Job, type Portfolio } from "./api";
import { b64, type Wallet } from "./wallet";
import { usd, signedUsd } from "./format";
import { MarketList } from "./components/MarketList";
import { TradePanel } from "./components/TradePanel";
import { JobSheet } from "./components/JobSheet";
import { Positions } from "./components/Positions";
import { UnderTheHood } from "./components/UnderTheHood";

// Drives a job to completion: polls it and performs wallet actions it asks for.
function useJobDriver(wallet: Wallet, onSettled: () => void) {
  const [job, setJob] = useState<Job | null>(null);
  const handled = useRef(new Set<string>());
  useEffect(() => {
    if (!job || job.status === "done" || job.status === "failed") return;
    let stop = false;
    const tick = async () => {
      if (stop) return;
      let j: Job;
      try { j = await api<Job>(`/jobs/${job.id}`); } catch { setTimeout(tick, 1000); return; }
      if (stop) return;
      setJob(j);
      if (j.status === "action_required" && j.action) {
        const key = j.id + JSON.stringify(j.action);
        if (!handled.current.has(key)) {
          handled.current.add(key);
          try {
            const results: Record<string, string | string[]> = {};
            if (j.action.kind === "sign") {
              for (const r of j.action.requests ?? []) {
                if (r.kind === "message") results[r.id] = await wallet.signMessage(r.message!);
                else if (r.kind === "typed_data") results[r.id] = await wallet.signTypedData(r.typed_data);
                else {
                  if (!wallet.solana) throw new Error("This account has no Solana wallet");
                  results[r.id] = r.kind === "solana_message"
                    ? b64.encode(await wallet.solana.signMessage(b64.decode(r.message_b64!)))
                    : b64.encode(await wallet.solana.signTransaction(b64.decode(r.transaction_b64!)));
                }
              }
            } else {
              const hashes: string[] = [];
              for (const tx of j.action.transactions ?? []) hashes.push(await wallet.sendTransaction(tx));
              results.hashes = hashes;
            }
            await api(`/jobs/${j.id}/action`, { results });
          } catch (e: any) {
            await api(`/jobs/${j.id}/action`, { error: e?.shortMessage || e?.message || String(e) }).catch(() => {});
          }
        }
      }
      if (j.status === "done" || j.status === "failed") { onSettled(); return; }
      setTimeout(tick, 500);
    };
    tick();
    return () => { stop = true; };
  }, [job?.id]);
  return { job, setJob };
}

export default function App({ cfg, wallet, email, onLogout, onExport }:
  { cfg: Config; wallet: Wallet; email: string | null; onLogout: () => void; onExport?: () => void }) {
  const [markets, setMarkets] = useState<AssetRow[]>([]);
  const [selected, setSelected] = useState<string>("BTC");
  const [pf, setPf] = useState<Portfolio | null>(null);
  const [tab, setTab] = useState<"positions" | "accounts">("positions");
  const [hoodTick, setHoodTick] = useState(0);

  const loadPf = useCallback(() => api<Portfolio>("/portfolio").then(setPf).catch(() => {}), []);
  const { job, setJob } = useJobDriver(wallet, () => { loadPf(); setHoodTick(t => t + 1); });

  useEffect(() => {
    const load = () => api<{ assets: AssetRow[] }>("/markets").then(d => setMarkets(d.assets)).catch(() => {});
    load(); const t = setInterval(load, 15000); return () => clearInterval(t);
  }, []);
  useEffect(() => { loadPf(); const t = setInterval(loadPf, 5000); return () => clearInterval(t); }, []);
  useEffect(() => {   // resume a job left running (e.g. after a reload)
    if (!job && pf?.pending_jobs?.length) setJob(pf.pending_jobs[0]);
  }, [pf?.pending_jobs?.length]);

  const asset = markets.find(m => m.asset === selected) ?? null;
  const start = (j: Job) => setJob(j);
  const venueFree = pf ? Object.values(pf.venues).reduce((t, v) => t + (v.exists ? v.free : 0), 0) : 0;
  const faucet = async () => { await api("/paper/faucet", {}); loadPf(); setHoodTick(t => t + 1); };
  const withdraw = async () => start(await api<Job>("/withdraw", {}));
  const sweepable = pf ? Object.values(pf.venues).reduce((s, v) => s + Math.max(0, v.free - 1.5), 0) : 0;

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand"><span className="logo">◆</span> Perps
          <span className={`mode ${cfg.mode}`}>{cfg.mode === "paper" ? "Paper" : "Live"}</span></div>
        <div className="balances">
          <div className="stat"><label>Total equity</label><b>{usd(pf?.equity)}</b>
            {pf && pf.upnl !== 0 && <span className={pf.upnl >= 0 ? "pos" : "neg"}>{signedUsd(pf.upnl)}</span>}</div>
          <div className="stat"><label>Cash</label><b>{usd(pf?.cash)}</b></div>
          <div className="stat" title="Collateral in your venue accounts: margin for open positions plus free balance kept there for the next trade">
            <label>On venues</label><b>{usd(pf?.venue_equity)}</b>
            {pf && venueFree > 0.005 && <span className="muted">{usd(venueFree)} free</span>}</div>
          {pf && pf.in_transit > 0.005 && <div className="stat transit" title={pf.transfers.map(t =>
            `${t.src} → ${t.dst}: ${usd(t.meta.receive ?? t.amount)} (${t.rail}, ${t.status})`).join("\n")}>
            <label>In transit</label><b>{usd(pf.in_transit)}</b>
            <span className="muted">{pf.transfers.filter(t => t.meta.sent).length} transfer{pf.transfers.filter(t => t.meta.sent).length === 1 ? "" : "s"}</span></div>}
        </div>
        <div className="actions">
          {cfg.mode === "paper"
            ? <button className="btn" onClick={faucet}>+ Add test cash</button>
            : <button className="btn" onClick={() => navigator.clipboard?.writeText(wallet.address)}
                title="Send USDC on Arbitrum to this address">Deposit: {wallet.address.slice(0, 6)}…{wallet.address.slice(-4)}</button>}
          <button className="btn" disabled={sweepable <= 0} onClick={withdraw}
            title="Move free collateral from every venue back to cash">Sweep to cash</button>
          {onExport && <button className="btn ghost" onClick={onExport}
            title="Show this wallet's private key (in Privy's secure window) to import it into MetaMask or Rabby">Export key</button>}
          <button className="btn ghost" onClick={onLogout} title={wallet.address}>{email ?? "Sign out"}</button>
        </div>
      </header>

      <main className="grid">
        <MarketList markets={markets} selected={selected} onSelect={setSelected} />
        <section className="center">
          <TradePanel asset={asset} cash={pf?.cash ?? 0} onJob={start} busy={!!job && ["running", "action_required"].includes(job.status)} cfg={cfg} />
          <div className="panel">
            <div className="tabs">
              <button className={tab === "positions" ? "on" : ""} onClick={() => setTab("positions")}>
                Positions {pf?.positions.length ? <span className="count">{pf.positions.length}</span> : null}</button>
              <button className={tab === "accounts" ? "on" : ""} onClick={() => setTab("accounts")}>Under the hood</button>
            </div>
            {tab === "positions"
              ? <Positions positions={pf?.positions ?? []} onClose={async (p) =>
                  start(await api<Job>("/close", { venue: p.venue, asset: p.asset }))} onSelect={setSelected} />
              : <UnderTheHood pf={pf} cfg={cfg} tick={hoodTick} onWithdraw={async (v) => start(await api<Job>("/withdraw", { venue: v }))} />}
          </div>
        </section>
      </main>
      {job && <JobSheet job={job} onDismiss={() => setJob(null)} />}
    </div>
  );
}
