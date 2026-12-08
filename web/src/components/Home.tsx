import { useMemo, useState } from "react";
import type { AssetRow } from "../api";
import { compact, px } from "../format";
import { AssetAvatar, Ic, Logo } from "./Icons";

export type Tradable = AssetRow & { tradable: string[]; lev: number };

const store = {
  get: (k: string) => { try { return localStorage.getItem(k); } catch { return null; } },
  set: (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};

export function Change({ v, big }: { v: number | null; big?: boolean }) {
  if (v == null) return <span className="chg muted">—</span>;
  return <span className={`chg ${v >= 0 ? "up" : "down"} ${big ? "big" : ""}`}>
    <i>{v >= 0 ? "▲" : "▼"}</i>{Math.abs(v).toFixed(2)}%</span>;
}

/** "$1.27" with the cents dimmed, like a bank balance. */
export function Balance({ value }: { value: number | null | undefined }) {
  const s = value == null ? "—" : "$" + Math.abs(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const [whole, cents] = s.split(".");
  return <span className="balance">{value != null && value < 0 ? "-" : ""}{whole}{cents != null && <em>.{cents}</em>}</span>;
}

export function AssetRowView({ m, onOpen }: { m: Tradable; onOpen: (a: string) => void }) {
  return (
    <button className="arow" onClick={() => onOpen(m.asset)}>
      <AssetAvatar asset={m.asset} venues={m.tradable} />
      <div className="arow-main">
        <div className="arow-name"><b>{m.asset}</b><span className="lev">{Math.round(m.lev)}x</span></div>
        <div className="muted">{compact(m.volume_24h)} Vol</div>
      </div>
      <div className="arow-px">
        <b>{px(m.price)}</b>
        <Change v={m.change_24h} />
      </div>
    </button>
  );
}

export function Home({ markets, equity, watch, onOpen, onDeposit, exchanges }:
  { markets: Tradable[]; equity: number | null; watch: Set<string>; onOpen: (a: string) => void;
    onDeposit: () => void; exchanges: number }) {
  const [tab, setTab] = useState<"watch" | "crypto" | "tradfi">(() => (store.get("tab") as any) || "crypto");
  const [banner, setBanner] = useState(() => store.get("banner") !== "off");
  const pick = (t: typeof tab) => { setTab(t); store.set("tab", t); };
  const rows = useMemo(() => markets.filter(m =>
    tab === "watch" ? watch.has(m.asset) : tab === "tradfi" ? m.category === "tradfi" : m.category !== "tradfi").slice(0, 200),
  [markets, tab, watch]);

  return (
    <div className="screen home">
      <div className="home-sticky">
      <header className="home-top">
        <Logo />
        <Balance value={equity} />
        <button className="icon-btn" onClick={onDeposit} aria-label="Add cash"><Ic.plus size={26} /></button>
      </header>
      <nav className="tabs3">
        <button className={tab === "watch" ? "on" : ""} onClick={() => pick("watch")}><Ic.star size={22} /> Watchlist</button>
        <button className={tab === "crypto" ? "on" : ""} onClick={() => pick("crypto")}>Crypto</button>
        <button className={tab === "tradfi" ? "on" : ""} onClick={() => pick("tradfi")}>Stocks <span className="new">New</span></button>
      </nav>
      </div>

      {banner && tab !== "watch" && (
        <div className="promo">
          <svg className="promo-art" viewBox="0 0 120 100" aria-hidden>
            <defs><pattern id="dots" width="6" height="6" patternUnits="userSpaceOnUse"><circle cx="1" cy="1" r=".8" fill="#12121222" /></pattern></defs>
            <rect width="120" height="100" fill="url(#dots)" />
            <path d="M0 70 C25 70 30 25 55 30 S85 75 100 50 L112 14" stroke="var(--up)" strokeWidth="6" fill="none" strokeLinecap="round" />
            <path d="M0 35 C25 30 35 80 60 70 S90 30 100 60 L106 92" stroke="var(--down)" strokeWidth="6" fill="none" strokeLinecap="round" />
          </svg>
          <div>
            <b>Go long or short</b>
            <p>Trade crypto, stocks and gold with up to 50x. Every order goes to the exchange with the best price.</p>
          </div>
          <button className="icon-btn x" onClick={() => { setBanner(false); store.set("banner", "off"); }} aria-label="Dismiss"><Ic.close size={20} /></button>
        </div>)}

      <div className="alist">
        {rows.map(m => <AssetRowView key={m.asset} m={m} onOpen={onOpen} />)}
        {!markets.length && <div className="empty">Loading markets…</div>}
        {markets.length > 0 && !rows.length && <div className="empty">{tab === "watch"
          ? "Tap the star on any market to add it here." : "Nothing here yet."}</div>}
      </div>
    </div>
  );
}

export function Search({ markets, onOpen }: { markets: Tradable[]; onOpen: (a: string) => void }) {
  const [q, setQ] = useState("");
  const rows = useMemo(() => {
    const s = q.trim().toLowerCase();
    return (s ? markets.filter(m => m.asset.toLowerCase().includes(s))
      .sort((a, b) => Number(!a.asset.toLowerCase().startsWith(s)) - Number(!b.asset.toLowerCase().startsWith(s)))
      : markets).slice(0, 100);
  }, [markets, q]);
  return (
    <div className="screen">
      <div className="search-bar"><Ic.search size={20} />
        <input autoFocus placeholder={`Search ${markets.length} markets`} value={q} onChange={e => setQ(e.target.value)} /></div>
      <div className="alist">
        {rows.map(m => <AssetRowView key={m.asset} m={m} onOpen={onOpen} />)}
        {!rows.length && <div className="empty">No market matches “{q}”.</div>}
      </div>
    </div>
  );
}
