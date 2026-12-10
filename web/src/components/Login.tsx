// First screens anyone sees: email, then the 6-digit code. Our own UI on top of
// Privy's headless email login (no Privy modal).
import { useEffect, useRef, useState } from "react";
import { Ic, Logo } from "./Icons";
import { Button, Field, Spinner } from "./ui";

export const APP_NAME = "Anyliquid";

function Hero() {
  return (
    <div className="login-hero">
      <div className="login-mark"><Logo size={88} /></div>
      <h1>Trade any market,<br />long or short</h1>
      <p>Crypto, stocks and gold with up to 50x. One balance, and every order goes to the exchange with the best price.</p>
    </div>
  );
}

export function LoginScreen({ onEmail, onCode, paper }:
  { onEmail: (email: string) => Promise<"code" | "done">; onCode?: (code: string) => Promise<void>; paper?: boolean }) {
  const [step, setStep] = useState<"email" | "code">("email");
  const [email, setEmail] = useState(() => { try { return localStorage.getItem("last:email") || ""; } catch { return ""; } });
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const valid = /^\S+@\S+\.\S+$/.test(email.trim());

  const submitEmail = async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!valid || busy) return;
    setBusy(true); setErr(null);
    try {
      try { localStorage.setItem("last:email", email.trim()); } catch { /* private mode */ }
      if (await onEmail(email.trim()) === "code") setStep("code");
    } catch (e: any) { setErr(friendly(e)); } finally { setBusy(false); }
  };

  if (step === "code" && onCode) return (
    <CodeStep email={email.trim()} onBack={() => { setStep("email"); setErr(null); }}
      onResend={() => onEmail(email.trim()).then(() => {})} onCode={onCode} />
  );

  return (
    <div className="login">
      <Hero />
      <form className="login-form" onSubmit={submitEmail}>
        <Field type="email" inputMode="email" autoComplete="email" autoFocus placeholder="Enter your email"
          lead={<Ic.mail size={20} />} value={email} onChange={e => setEmail(e.target.value)} />
        {err && <div className="form-err">{err}</div>}
        <Button disabled={!valid || busy}>{busy ? <Spinner size={20} /> : "Explore app"}</Button>
        <p className="login-fine">{paper
          ? "Practice mode: real prices, pretend money."
          : "We'll email you a code. No password, no seed phrase. Your money stays in your own wallet."}</p>
      </form>
    </div>
  );
}

function CodeStep({ email, onBack, onResend, onCode }:
  { email: string; onBack: () => void; onResend: () => Promise<void>; onCode: (code: string) => Promise<void> }) {
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [resent, setResent] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => { input.current?.focus(); }, []);
  useEffect(() => {
    if (code.length !== 6 || busy) return;
    setBusy(true); setErr(null);
    onCode(code).catch(e => { setErr(friendly(e)); setCode(""); setBusy(false); });
  }, [code]);
  return (
    <div className="login">
      <div className="login-top"><button className="ib-plain" onClick={onBack} aria-label="Back"><Ic.back size={26} /></button></div>
      <div className="login-hero left">
        <h1>Check your email</h1>
        <p>Enter the 6-digit code we sent to <b>{email}</b></p>
      </div>
      <label className="otp" onClick={() => input.current?.focus()}>
        <input ref={input} value={code} inputMode="numeric" autoComplete="one-time-code" maxLength={6}
          onChange={e => setCode(e.target.value.replace(/\D/g, "").slice(0, 6))} aria-label="6-digit code" />
        {Array.from({ length: 6 }, (_, i) => (
          <span key={i} className={`otp-box ${i === code.length && !busy ? "cur" : ""} ${code[i] ? "filled" : ""}`}>{code[i] ?? ""}</span>))}
      </label>
      {err && <div className="form-err center">{err}</div>}
      <div className="otp-foot">
        {busy ? <span className="muted"><Spinner size={18} /> Signing you in…</span>
          : <button className="link-btn" disabled={resent}
              onClick={async () => { setResent(true); await onResend().catch(e => setErr(friendly(e))); }}>
              {resent ? "Code sent again" : "Resend code"}</button>}
      </div>
    </div>
  );
}

/** Full-screen wait while the wallet and session are set up. */
export function SettingUp({ error, onRetry, onSignOut }:
  { error?: string | null; onRetry?: () => void; onSignOut?: () => void }) {
  return (
    <div className="login center">
      <div className="login-mark"><Logo size={88} /></div>
      {error ? <>
        <h2>Something went wrong</h2>
        <p className="muted">{error}</p>
        {onRetry && <Button kind="secondary" onClick={onRetry}>Try again</Button>}
        {onSignOut && <button className="link-btn muted" onClick={onSignOut}>Use a different email</button>}
      </> : <>
        <Spinner size={28} />
        <p className="muted">Setting up your account…</p>
      </>}
    </div>
  );
}

function friendly(e: any): string {
  const m = String(e?.message ?? e ?? "");
  if (/invalid.*code|code.*invalid|incorrect/i.test(m)) return "That code didn't work. Check it and try again.";
  if (/expired/i.test(m)) return "That code expired. Tap Resend code.";
  if (/too many|rate/i.test(m)) return "Too many tries. Wait a minute and try again.";
  if (/network|fetch/i.test(m)) return "No connection. Check your internet and try again.";
  return m || "Something went wrong. Try again.";
}
