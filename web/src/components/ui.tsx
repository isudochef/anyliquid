// The app's small component kit. Every screen builds from these, so buttons,
// fields, sheets and toasts look the same everywhere (Fomo-style).
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { Ic } from "./Icons";

type BtnKind = "primary" | "secondary" | "ghost" | "danger";
export function Button({ kind = "primary", size = "lg", className = "", ...p }:
  { kind?: BtnKind; size?: "lg" | "md" | "sm" } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return <button {...p} className={`b b-${kind} b-${size} ${className}`} />;
}

/** Round icon button (profile header, cash card). */
export function IconButton({ label, children, className = "", ...p }:
  { label: string } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return <button {...p} aria-label={label} title={label} className={`ib ${className}`}>{children}</button>;
}

/** Accent text action with a leading plus, like "Add a bio". */
export function TextAction({ children, ...p }: React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return <button {...p} className="ta"><span className="ta-plus"><Ic.plusBare size={16} /></span>{children}</button>;
}

export function Field({ label, aside, lead, ...p }:
  { label?: string; aside?: React.ReactNode; lead?: React.ReactNode } & React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <label className="field">
      {(label || aside) && <span className="field-label"><span>{label}</span>{aside && <span>{aside}</span>}</span>}
      <span className="field-box">{lead && <span className="field-prefix">{lead}</span>}<input {...p} /></span>
    </label>
  );
}

/** A tappable card with a title, a line of detail and an icon on the right. */
export function OptionCard({ title, tag, detail, icon, onClick, disabled }:
  { title: string; tag?: string; detail?: React.ReactNode; icon?: React.ReactNode; onClick?: () => void; disabled?: boolean }) {
  return (
    <button className="opt" onClick={onClick} disabled={disabled}>
      <span className="opt-text">
        <span className="opt-title">{title}{tag && <span className="opt-tag">{tag}</span>}</span>
        {detail && <span className="opt-detail">{detail}</span>}
      </span>
      {icon && <span className="opt-icon">{icon}</span>}
    </button>
  );
}

/** Bottom sheet: grabber, centered title, optional back chevron. Tap outside to close. */
export function Sheet({ title, subtitle, onClose, onBack, children, tall }:
  { title?: string; subtitle?: React.ReactNode; onClose: () => void; onBack?: () => void;
    children: React.ReactNode; tall?: boolean }) {
  useEffect(() => {
    const k = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    addEventListener("keydown", k); return () => removeEventListener("keydown", k);
  }, [onClose]);
  return (
    <div className="sheet-backdrop" onClick={onClose}>
      <div className={`bsheet ${tall ? "tall" : ""}`} onClick={e => e.stopPropagation()} role="dialog" aria-label={title}>
        <button className="grabber top" onClick={onClose} aria-label="Close" />
        {(title || onBack) && (
          <div className="bsheet-head">
            {onBack ? <button className="ib-plain" onClick={onBack} aria-label="Back"><Ic.back size={24} /></button> : <span />}
            <h2>{title}</h2><span />
          </div>)}
        {subtitle && <div className="bsheet-sub">{subtitle}</div>}
        {children}
      </div>
    </div>
  );
}

/** "Open • Closed" style two-way switch. */
export function Segmented<T extends string>({ value, options, onChange }:
  { value: T; options: { id: T; label: React.ReactNode }[]; onChange: (v: T) => void }) {
  return (
    <div className="seg">
      {options.map(o => <button key={o.id} className={o.id === value ? "on" : ""} onClick={() => onChange(o.id)}>{o.label}</button>)}
    </div>
  );
}

/** Outlined filter chips ("All · Tokens · Perps"). */
export function Chips<T extends string>({ value, options, onChange }:
  { value: T; options: { id: T; label: string }[]; onChange: (v: T) => void }) {
  return (
    <div className="chips">
      {options.map(o => <button key={o.id} className={o.id === value ? "on" : ""} onClick={() => onChange(o.id)}>{o.label}</button>)}
    </div>
  );
}

export function Spinner({ size = 22 }: { size?: number }) {
  return <span className="spinner" style={{ width: size, height: size }} aria-label="Loading" />;
}

// ---- toasts ---------------------------------------------------------------
type Toast = { id: number; text: string; kind: "ok" | "error" };
const ToastCtx = createContext<(text: string, kind?: Toast["kind"]) => void>(() => {});
export const useToast = () => useContext(ToastCtx);

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const n = useRef(0);
  const show = useCallback((text: string, kind: Toast["kind"] = "ok") => {
    const id = ++n.current;
    setToasts(t => [...t.slice(-1), { id, text, kind }]);
    setTimeout(() => setToasts(t => t.filter(x => x.id !== id)), 2200);
  }, []);
  return (
    <ToastCtx.Provider value={show}>
      {children}
      <div className="toasts" aria-live="polite">
        {toasts.map(t => <div key={t.id} className={`toast ${t.kind}`}>
          {t.kind === "ok" ? <Ic.check size={20} /> : <Ic.close size={18} />}{t.text}</div>)}
      </div>
    </ToastCtx.Provider>
  );
}

/** Copy to clipboard and confirm with a toast. */
export function useCopy() {
  const toast = useToast();
  return async (text: string, what = "address") => {
    try { await navigator.clipboard.writeText(text); toast(`Copied ${what}`); }
    catch { toast("Couldn't copy", "error"); }
  };
}

// ---- identity -------------------------------------------------------------
const ADJ = ["Shiny", "Quiet", "Brave", "Lucky", "Swift", "Calm", "Bold", "Sunny", "Clever", "Witty",
  "Gentle", "Rapid", "Cosmic", "Golden", "Silent", "Mellow", "Electric", "Frosty", "Lively", "Noble"];
const MID = ["Sound", "Stone", "River", "Cloud", "Ember", "Pixel", "Maple", "Comet", "Velvet", "Harbor",
  "Copper", "Meadow", "Echo", "Lunar", "Coral", "Nimbus", "Cedar", "Prism", "Willow", "Orbit"];
const ANIMAL = ["Stoat", "Otter", "Falcon", "Lynx", "Panda", "Heron", "Badger", "Koala", "Marten", "Gecko",
  "Raven", "Bison", "Ferret", "Puffin", "Tapir", "Walrus", "Jaguar", "Mantis", "Osprey", "Yak"];
const AVATAR_BG = ["#ff8a4c", "#5b6bff", "#22c55e", "#f2b84b", "#e879f9", "#38bdf8", "#fb7185", "#a78bfa"];

/** A friendly, stable name for a wallet address (no personal data). */
export function handleFor(address: string) {
  const h = (i: number) => parseInt(address.slice(2 + i * 6, 8 + i * 6), 16) || 0;
  return ADJ[h(0) % ADJ.length] + MID[h(1) % MID.length] + ANIMAL[h(2) % ANIMAL.length];
}

export function ProfileAvatar({ address, size = 96, src }: { address: string; size?: number; src?: string | null }) {
  const bg = AVATAR_BG[(parseInt(address.slice(-4), 16) || 0) % AVATAR_BG.length];
  if (src) return (
    <span className="pavatar" style={{ width: size, height: size }}>
      <img src={src} alt="" width={size} height={size} className="pavatar-img" /></span>);
  return (
    <span className="pavatar" style={{ width: size, height: size, background: bg }}>
      <svg width={size * .6} height={size * .6} viewBox="0 0 64 64" aria-hidden>
        <path d="M6 16c16 0 20 16 32 16M6 32h32M6 48c16 0 20-16 32-16" stroke="#121212" strokeWidth="6" fill="none" strokeLinecap="round" />
        <circle cx="46" cy="32" r="9" fill="#fffdf7" stroke="#121212" strokeWidth="4" />
      </svg>
    </span>
  );
}
