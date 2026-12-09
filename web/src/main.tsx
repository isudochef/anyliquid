import "./polyfills";
import { StrictMode, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { PrivyProvider, useCreateWallet, useLoginWithEmail, usePrivy, useWallets } from "@privy-io/react-auth";
import {
  useCreateWallet as useCreateSolanaWallet,
  useWallets as useSolanaWallets, useSignMessage as useSolanaSignMessage,
  useSignTransaction as useSolanaSignTransaction,
} from "@privy-io/react-auth/solana";
import { arbitrum, base, bsc, monad } from "viem/chains";
import { api, loadSession, saveSession, sessionFor, setToken, type Config, type Session } from "./api";
import { b64, devWallet, katana, privyWallet, rise, robinhood, type SolanaSigner, type Wallet } from "./wallet";
import App from "./App";
import { LoginScreen, SettingUp } from "./components/Login";
import { ToastProvider } from "./components/ui";
import "./styles.css";
import { initAnalytics, track } from "./analytics";

async function serverLogin(w: Wallet, email: string | null, privyToken: string | null) {
  const { message } = await api<{ message: string }>("/auth/nonce", { address: w.address });
  const signature = await w.signMessage(message);
  const { token, user } = await api<{ token: string; user: { solana_address?: string | null } }>("/auth/login",
    { address: w.address, signature, email, privy_token: privyToken });
  setToken(token);
  saveSession(sessionFor(token, w.address, email, user?.solana_address ?? null));
  track("login", { method: privyToken ? "email" : "dev" });
}

/** A wallet whose address is known now (from the saved session) and whose
 * signing waits until Privy has loaded the embedded wallet. */
function deferredWallet(address: `0x${string}`, real: Promise<Wallet>): Wallet {
  const get = () => Promise.race([real, new Promise<never>((_, no) =>
    setTimeout(() => no(new Error("Your wallet is still loading. Try again in a moment.")), 20000))]);
  return {
    address, kind: "privy",
    signMessage: async (m) => (await get()).signMessage(m),
    signTypedData: async (td) => (await get()).signTypedData(td),
    sendTransaction: async (tx) => (await get()).sendTransaction(tx),
  };
}

function DevGate({ cfg }: { cfg: Config }) {
  const [wallet, setWallet] = useState<Wallet | null>(null);
  const [email, setEmail] = useState<string | null>(null);
  if (wallet) return <App cfg={cfg} wallet={wallet} email={email} onLogout={() => { setToken(null); setWallet(null); }} />;
  return <LoginScreen paper={cfg.mode === "paper"} onEmail={async (e) => {
    const w = devWallet(e);
    await serverLogin(w, e, null);
    setEmail(e); setWallet(w);
    return "done";
  }} />;
}

function PrivyGate({ cfg }: { cfg: Config }) {
  const { ready, authenticated, logout, getAccessToken, user, exportWallet } = usePrivy();
  const { sendCode, loginWithCode } = useLoginWithEmail();
  const { wallets } = useWallets();
  const { createWallet } = useCreateWallet();
  const { wallets: solWallets, ready: solReady } = useSolanaWallets();
  const { createWallet: createSolanaWallet } = useCreateSolanaWallet();
  const { signMessage: solSignMessage } = useSolanaSignMessage();
  const { signTransaction: solSignTransaction } = useSolanaSignTransaction();
  const embedded = wallets.find(w => w.walletClientType === "privy");
  const solEmbedded = solWallets[0];
  const [err, setErr] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  // Returning user: open the app straight from the saved session; the real
  // wallet is plugged in behind it once Privy has loaded.
  const [session, setSession] = useState<Session | null>(() => {
    const s = loadSession(); if (s) setToken(s.token); return s;
  });
  const pending = useRef<{ promise: Promise<Wallet>; resolve: (w: Wallet) => void } | null>(null);
  if (!pending.current) {
    let resolve!: (w: Wallet) => void;
    pending.current = { promise: new Promise<Wallet>(r => { resolve = r; }), resolve };
  }
  const [wallet, setWallet] = useState<Wallet | null>(() =>
    session ? deferredWallet(session.address as `0x${string}`, pending.current!.promise) : null);

  const signOut = () => {
    setToken(null); saveSession(null); setSession(null); setWallet(null);
    pending.current = null; logout();
  };
  useEffect(() => {
    const expired = () => { setSession(null); setWallet(null); setAttempt(a => a + 1); };
    addEventListener("session-expired", expired); return () => removeEventListener("session-expired", expired);
  }, []);
  // Privy finished loading: confirm the saved session is still this login.
  useEffect(() => {
    if (!ready || !session) return;
    if (!authenticated) { saveSession(null); setToken(null); setSession(null); setWallet(null); return; }
    if (embedded && embedded.address.toLowerCase() !== session.address.toLowerCase()) {
      saveSession(null); setToken(null); setSession(null); setWallet(null);
    }
  }, [ready, authenticated, embedded?.address]);
  // Code accepted but no embedded wallet yet: Privy usually makes it within a
  // few seconds. If it hasn't, create it ourselves, then give up with an error
  // (instead of an endless spinner).
  useEffect(() => {
    if (!ready || !authenticated || embedded || session) return;
    let off = false;
    const t = setTimeout(async () => {
      try { await createWallet(); }
      catch (e: any) {
        if (off) return;
        const m = e?.message ?? String(e);
        if (!/already has/i.test(m)) setErr(`We couldn't set up your wallet (${m}). Try again, or use a different browser.`);
      }
    }, 10000);
    const giveUp = setTimeout(() => { if (!off) setErr("Setting up your wallet is taking too long. Try again, or use a different browser."); }, 40000);
    return () => { off = true; clearTimeout(t); clearTimeout(giveUp); };
  }, [ready, authenticated, embedded?.address, !!session, attempt]);
  // Real signer for the embedded wallet, whichever path got us here.
  useEffect(() => {
    if (!authenticated || !embedded) return;
    let off = false;
    (async () => {
      try {
        const real = await privyWallet(embedded as any);
        if (off) return;
        pending.current?.resolve(real);
        if (!session) {
          await serverLogin(real, user?.email?.address ?? null, await getAccessToken());
          if (off) return;
          setSession(loadSession());
          setWallet(real);
        }
      } catch (e: any) { if (!off) setErr(e.message); }
    })();
    return () => { off = true; };
  }, [authenticated, embedded?.address, attempt, !!session]);
  // Every login should have a Solana wallet too (Pacifica). Privy makes it at
  // sign-up, but not always: e.g. when the EVM wallet was created another way
  // first. If it's missing once the app is open, create it here; the link
  // effect below then registers it with the server.
  const solTried = useRef(false);
  useEffect(() => {
    if (!wallet || !authenticated || !solReady || solEmbedded || solTried.current) return;
    const hasSol = (user?.linkedAccounts ?? []).some((a: any) =>
      a.type === "wallet" && a.chainType === "solana" && a.walletClientType === "privy");
    if (hasSol) return;
    const t = setTimeout(() => {
      solTried.current = true;
      createSolanaWallet().catch(e => console.warn("Solana wallet creation failed", e));
    }, 3000);
    return () => clearTimeout(t);
  }, [!!wallet, authenticated, solReady, solEmbedded?.address, user?.linkedAccounts?.length]);

  // Pacifica accounts are owned by the Solana side of the same login. Link it
  // with the server once; after that just attach the signer.
  useEffect(() => {
    if (!wallet || !solEmbedded || wallet.solana) return;
    const solana: SolanaSigner = {
      address: solEmbedded.address,
      signMessage: async (m) => (await solSignMessage({ message: m, wallet: solEmbedded })).signature,
      signTransaction: async (t) =>
        (await solSignTransaction({ transaction: t, wallet: solEmbedded })).signedTransaction,
    };
    if (session?.solana_address === solana.address) { setWallet(w => w && { ...w, solana }); return; }
    (async () => {
      try {
        const { message } = await api<{ message: string }>("/auth/solana/nonce", {});
        const sig = await solana.signMessage(new TextEncoder().encode(message));
        await api("/auth/solana", { address: solana.address, signature_b64: b64.encode(sig) });
        const s = loadSession();
        if (s) { s.solana_address = solana.address; saveSession(s); setSession(s); }
        setWallet(w => w && { ...w, solana });
      } catch (e: any) { console.warn("Solana wallet link failed", e); }
    })();
  }, [wallet?.address, solEmbedded?.address]);

  if (wallet) return <App cfg={cfg} wallet={wallet} email={user?.email?.address ?? session?.email ?? null}
    onExport={() => exportWallet({ address: wallet.address }).catch(e => alert(e?.message ?? e))}
    onLogout={signOut} />;
  if (!ready || authenticated) return <SettingUp error={err} onRetry={() => { setErr(null); setAttempt(a => a + 1); }}
    onSignOut={authenticated ? signOut : undefined} />;
  return <LoginScreen onEmail={async (email) => { await sendCode({ email }); return "code"; }}
    onCode={async (code) => { await loginWithCode({ code }); }} />;
}

async function boot() {
  const root = createRoot(document.getElementById("root")!);
  let cfg: Config;
  try { cfg = await api<Config>("/config"); } catch {
    root.render(<SettingUp error="Can't reach the server. Check your connection and reload." onRetry={() => location.reload()} />);
    return;
  }
  initAnalytics({ paper: cfg.mode === "paper" });
  root.render(
    <StrictMode><ToastProvider>
      {cfg.privy_app_id ? (
        <PrivyProvider appId={cfg.privy_app_id} config={{
          loginMethods: ["email"],
          embeddedWallets: { ethereum: { createOnLogin: "users-without-wallets" },
            solana: { createOnLogin: "users-without-wallets" }, showWalletUIs: false },
          defaultChain: arbitrum, supportedChains: [arbitrum, bsc, monad, robinhood, rise, base, katana],
          appearance: { theme: "#efe9dc", accentColor: "#121212" },
        }}>
          <PrivyGate cfg={cfg} />
        </PrivyProvider>
      ) : <DevGate cfg={cfg} />}
    </ToastProvider></StrictMode>,
  );
}
boot();

// Installable app (PWA). Not on localhost, so dev never serves stale files.
if (location.hostname !== "localhost" && "serviceWorker" in navigator) {
  addEventListener("load", () => { navigator.serviceWorker.register("/sw.js").catch(() => {}); });
}
