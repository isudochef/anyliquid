import { useState } from "react";
import type { Config, Portfolio } from "../api";
import { usd } from "../format";
import { Ic } from "./Icons";

export function Account({ cfg, address, email, pf, onFaucet, onExport, onLogout }:
  { cfg: Config; address: string; email: string | null; pf: Portfolio | null;
    onFaucet: () => void; onExport?: () => void; onLogout: () => void }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try { await navigator.clipboard.writeText(address); setCopied(true); setTimeout(() => setCopied(false), 1500); } catch { /* denied */ }
  };
  return (
    <div className="screen">
      <header className="page-head"><h1>Account</h1>
        <span className={`mode ${cfg.mode}`}>{cfg.mode === "paper" ? "Paper" : "Live"}</span></header>

      <div className="card">
        <div className="card-title">Add cash</div>
        {cfg.mode === "paper" ? <>
          <p className="muted">Paper mode: live prices, simulated money.</p>
          <button className="wide-btn accent" onClick={onFaucet}>Add test cash</button>
        </> : <>
          <p className="muted">Send <b>USDC on Arbitrum</b> to your wallet. It shows up as cash; you never need ETH{cfg.gasless ? " (network fees are paid in USDC, at cost)" : ""}.</p>
          <button className="addr" onClick={copy}><code>{address}</code>{copied ? <span className="up small">Copied</span> : <Ic.copy size={18} />}</button>
          <p className="muted small">Only USDC on Arbitrum. Other tokens or networks sent here won't show up.</p>
        </>}
        <div className="kv"><span>Cash</span><b>{usd(pf?.cash)}</b></div>
      </div>

      <div className="card">
        <div className="card-title">Sign-in</div>
        <div className="kv"><span>Email</span><b>{email ?? "—"}</b></div>
        <div className="kv"><span>Wallet</span><code>{address.slice(0, 6)}…{address.slice(-4)}</code></div>
        {onExport && <button className="wide-btn" onClick={onExport}>Export private key</button>}
        <button className="wide-btn danger" onClick={onLogout}>Sign out</button>
      </div>
      <p className="note">Non-custodial: your cash stays in your own wallet, and each exchange account belongs to it. We can place trades for you but can never withdraw.</p>
    </div>
  );
}
