import "./polyfills";
import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { PrivyProvider, useLoginWithEmail, usePrivy, useWallets } from "@privy-io/react-auth";
import {
  useWallets as useSolanaWallets, useSignMessage as useSolanaSignMessage,
  useSignTransaction as useSolanaSignTransaction,
} from "@privy-io/react-auth/solana";
import { arbitrum, bsc } from "viem/chains";
import { api, setToken, type Config } from "./api";
import { b64, devWallet, privyWallet, type SolanaSigner, type Wallet } from "./wallet";
import App from "./App";
import { LoginScreen, SettingUp } from "./components/Login";
import { ToastProvider } from "./components/ui";
import "./styles.css";

async function serverLogin(w: Wallet, email: string | null, privyToken: string | null) {
  const { message } = await api<{ message: string }>("/auth/nonce", { address: w.address });
  const signature = await w.signMessage(message);
  const { token } = await api<{ token: string }>("/auth/login",
    { address: w.address, signature, email, privy_token: privyToken });
  setToken(token);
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
  const { wallets: solWallets } = useSolanaWallets();
  const { signMessage: solSignMessage } = useSolanaSignMessage();
  const { signTransaction: solSignTransaction } = useSolanaSignTransaction();
  const [wallet, setWallet] = useState<Wallet | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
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
  }, [authenticated, embedded?.address, attempt]);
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
  if (!ready || authenticated) return <SettingUp error={err} onRetry={() => { setErr(null); setAttempt(a => a + 1); }} />;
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
  root.render(
    <StrictMode><ToastProvider>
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
    </ToastProvider></StrictMode>,
  );
}
boot();
