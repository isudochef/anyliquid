import "./polyfills";
import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { PrivyProvider, usePrivy, useWallets } from "@privy-io/react-auth";
import {
  useWallets as useSolanaWallets, useSignMessage as useSolanaSignMessage,
  useSignTransaction as useSolanaSignTransaction,
} from "@privy-io/react-auth/solana";
import { arbitrum, bsc } from "viem/chains";
import { api, setToken, type Config } from "./api";
import { b64, devWallet, privyWallet, type SolanaSigner, type Wallet } from "./wallet";
import App from "./App";
import { Logo } from "./components/Icons";
import "./styles.css";

async function serverLogin(w: Wallet, email: string | null, privyToken: string | null) {
  const { message } = await api<{ message: string }>("/auth/nonce", { address: w.address });
  const signature = await w.signMessage(message);
  const { token } = await api<{ token: string }>("/auth/login",
    { address: w.address, signature, email, privy_token: privyToken });
  setToken(token);
}

function Shell({ cfg, children }: { cfg: Config; children: React.ReactNode }) {
  return (
    <div className="login">
      <div className="login-card">
        <div className="brand"><Logo size={36} /> Perps</div>
        <h1>One balance.<br />Every perp DEX.</h1>
        <p className="muted">Sign in with email. We set up your accounts on {cfg.venues.map(v => v.name).join(", ")} behind the scenes.</p>
        {children}
        {cfg.mode === "paper" && <p className="hint">Paper mode: live prices and order books, simulated money.</p>}
      </div>
    </div>
  );
}

function DevGate({ cfg }: { cfg: Config }) {
  const [email, setEmail] = useState(() => { try { return localStorage.getItem("dev:email") || ""; } catch { return ""; } });
  const [wallet, setWallet] = useState<Wallet | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const go = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true); setErr(null);
    try {
      const w = devWallet(email);
      await serverLogin(w, email, null);
      try { localStorage.setItem("dev:email", email); } catch { /* ignore */ }
      setWallet(w);
    } catch (e: any) { setErr(e.message); } finally { setBusy(false); }
  };
  if (wallet) return <App cfg={cfg} wallet={wallet} email={email} onLogout={() => { setToken(null); setWallet(null); }} />;
  return (
    <Shell cfg={cfg}>
      <form onSubmit={go} className="login-form">
        <input type="email" required placeholder="you@example.com" value={email} onChange={e => setEmail(e.target.value)} />
        <button className="btn primary" disabled={busy}>{busy ? "Signing in…" : "Continue with email"}</button>
        {err && <div className="error">{err}</div>}
        <p className="hint">Dev login: no Privy app configured, so a local wallet is created for this email.</p>
      </form>
    </Shell>
  );
}

function PrivyGate({ cfg }: { cfg: Config }) {
  const { ready, authenticated, login, logout, getAccessToken, user, exportWallet } = usePrivy();
  const { wallets } = useWallets();
  const { wallets: solWallets } = useSolanaWallets();
  const { signMessage: solSignMessage } = useSolanaSignMessage();
  const { signTransaction: solSignTransaction } = useSolanaSignTransaction();
  const [wallet, setWallet] = useState<Wallet | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const embedded = wallets.find(w => w.walletClientType === "privy");
  const solEmbedded = solWallets[0];
  useEffect(() => {
    if (!authenticated || !embedded || wallet) return;
    (async () => {
      try {
        const w = await privyWallet(embedded as any);
        await serverLogin(w, user?.email?.address ?? null, await getAccessToken());
        setWallet(w);
      } catch (e: any) { setErr(e.message); }
    })();
  }, [authenticated, embedded?.address]);
  // Pacifica accounts are owned by the Solana side of the same login: link it once.
  useEffect(() => {
    if (!wallet || !solEmbedded || wallet.solana) return;
    (async () => {
      const solana: SolanaSigner = {
        address: solEmbedded.address,
        signMessage: async (m) => (await solSignMessage({ message: m, wallet: solEmbedded })).signature,
        signTransaction: async (t) =>
          (await solSignTransaction({ transaction: t, wallet: solEmbedded })).signedTransaction,
      };
      try {
        const { message } = await api<{ message: string }>("/auth/solana/nonce", {});
        const sig = await solana.signMessage(new TextEncoder().encode(message));
        await api("/auth/solana", { address: solana.address, signature_b64: b64.encode(sig) });
        setWallet({ ...wallet, solana });
      } catch (e: any) { console.warn("Solana wallet link failed", e); }
    })();
  }, [wallet?.address, solEmbedded?.address]);
  if (wallet) return <App cfg={cfg} wallet={wallet} email={user?.email?.address ?? null}
    onExport={() => exportWallet({ address: wallet.address }).catch(e => alert(e?.message ?? e))}
    onLogout={() => { setToken(null); setWallet(null); logout(); }} />;
  return (
    <Shell cfg={cfg}>
      <button className="btn primary" disabled={!ready || authenticated} onClick={login}>
        {authenticated ? "Setting up your wallet…" : "Sign in"}
      </button>
      {err && <div className="error">{err}</div>}
    </Shell>
  );
}

async function boot() {
  const root = createRoot(document.getElementById("root")!);
  let cfg: Config;
  try { cfg = await api<Config>("/config"); } catch {
    root.render(<div className="login"><div className="login-card"><h1>Server unreachable</h1>
      <p className="muted">Start the API: <code>cd server && .venv/bin/uvicorn app.main:app --port 8000</code></p></div></div>);
    return;
  }
  root.render(
    <StrictMode>
      {cfg.privy_app_id ? (
        <PrivyProvider appId={cfg.privy_app_id} config={{
          loginMethods: ["email"],
          embeddedWallets: { ethereum: { createOnLogin: "users-without-wallets" },
            solana: { createOnLogin: "users-without-wallets" }, showWalletUIs: false },
          defaultChain: arbitrum, supportedChains: [arbitrum, bsc],
          appearance: { theme: "dark" },
        }}>
          <PrivyGate cfg={cfg} />
        </PrivyProvider>
      ) : <DevGate cfg={cfg} />}
    </StrictMode>,
  );
}
boot();
