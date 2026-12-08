// Profile tab (Fomo-style): who you are, what your account is worth over time,
// your cash, and your positions. Settings, deposit and exchange balances open
// as bottom sheets from here.
import { useEffect, useMemo, useState } from "react";
import QRCode from "qrcode";
import { api, type Config, type ExitEst, type History, type Me, type Portfolio } from "../api";
import { eta, signedUsd, usd } from "../format";
import { Balance } from "./Home";
import { Ic, VenueIcon } from "./Icons";
import { Button, IconButton, OptionCard, ProfileAvatar, Segmented, Sheet, handleFor, useCopy } from "./ui";
import { UnderTheHood } from "./UnderTheHood";
import { ClosedRow, PositionRow, type SheetTarget } from "./PositionSheet";

type Range = "24h" | "7d" | "30d" | "all";

export function Profile({ cfg, address, email, pf, tick, busy, me, onMe, onOpenAsset, onPositions, onSweep, onWithdraw,
  onExport, onLogout, onDeposit, onPosition }:
  { cfg: Config; address: string; email: string | null; pf: Portfolio | null; tick: number; busy: boolean;
    me: Me; onMe: (m: Me) => void;
    onOpenAsset: (a: string) => void; onPositions: (tab?: string) => void; onSweep: () => void;
    onWithdraw: (venue: string) => void; onExport?: () => void; onLogout: () => void; onDeposit: () => void;
    onPosition: (t: SheetTarget) => void }) {
  const [sheet, setSheet] = useState<null | "settings" | "exchanges" | "edit">(null);
  const [hist, setHist] = useState<History | null>(null);
  const [joined, setJoined] = useState<number | null>(null);
  const [tab, setTab] = useState<"open" | "closed">("open");
  const name = me.username || handleFor(address);
  const n = pf?.positions.length ?? 0;
  useEffect(() => { api<History>("/history").then(setHist).catch(() => {}); }, [n, tick]);

  const stats = useMemo(() => {
    const c = hist?.closed ?? [];
    const hold = c.length ? c.reduce((s, x) => s + (x.closed_at - x.opened_at), 0) / c.length : null;
    return { hold, trades: hist?.trades.filter(t => t.status === "filled").length ?? 0 };
  }, [hist]);
  const parkedTotal = Object.values(pf?.parked ?? {}).reduce((s, x) => s + x, 0);
  const onExchanges = pf ? pf.venue_equity + pf.in_transit + parkedTotal : 0;

  return (
    <div className="screen profile">
      <div className="profile-top">
        <IconButton label="History" onClick={() => onPositions("closed")}><Ic.history size={24} /></IconButton>
        <IconButton label="Settings" onClick={() => setSheet("settings")}><Ic.gear size={24} /></IconButton>
      </div>
      <button className="pavatar-edit" onClick={() => setSheet("edit")} aria-label="Change profile picture">
        <ProfileAvatar address={address} src={me.avatar} size={92} />
        <span className="pavatar-pen"><Ic.edit size={16} /></span></button>
      <h1 className="profile-name">{name}</h1>
      <div className="muted profile-handle">@{name}{cfg.mode === "paper" && <span className="mode-tag">Practice</span>}</div>
      <button className="link-btn edit-profile" onClick={() => setSheet("edit")}>Edit profile</button>
      <div className="profile-stats">
        {stats.hold != null && <span><Ic.history size={18} />{holdText(stats.hold)} avg. hold</span>}
        <span><Ic.swap size={18} />{stats.trades} trade{stats.trades === 1 ? "" : "s"}</span>
        {joined && <span><Ic.info size={18} />Joined {new Date(joined * 1000).toLocaleDateString([], { month: "short", year: "numeric" })}</span>}
      </div>

      <EquityChart equity={pf?.equity ?? null} onJoined={setJoined} />

      <div className="cash-card">
        <span className="cash-ic"><Ic.dollar size={26} /></span>
        <div className="cash-text"><span className="muted">Cash balance</span><b>{usd(pf?.cash)}</b></div>
        <IconButton label="Add cash" className="sq" onClick={onDeposit}><Ic.plusBare size={26} /></IconButton>
        <IconButton label="More" className="sq" onClick={() => setSheet("exchanges")}><Ic.dots size={26} /></IconButton>
      </div>
      {onExchanges > 0.005 && (
        <button className="sub-card" onClick={() => setSheet("exchanges")}>
          <span className="muted">On exchanges</span><b>{usd(onExchanges)}</b><Ic.back size={18} className="muted flip" />
        </button>)}

      <div className="sec-row">
        <h2>Positions{tab === "open" ? ` (${n})` : hist ? ` (${hist.closed.length})` : ""}</h2>
        <Segmented value={tab} onChange={setTab} options={[
          { id: "open", label: <>Open{n > 0 && <i className="live-dot" />}</> }, { id: "closed", label: "Closed" }]} />
      </div>
      {tab === "open"
        ? (n ? pf!.positions.map(p => <PositionRow key={p.venue + p.asset} p={p}
              onOpen={() => onPosition({ kind: "open", venue: p.venue, asset: p.asset })} />)
          : <EmptyLine text="No open positions. Pick a market and go long or short." />)
        : (hist?.closed.length ? hist.closed.slice(0, 20).map(c => (
            <ClosedRow key={c.venue + c.asset + c.closed_at} c={c} onOpen={() => onPosition({ kind: "closed", c })} />))
          : <EmptyLine text="Positions you close show up here with their result." />)}
      {(tab === "closed" ? (hist?.closed.length ?? 0) > 20 : false) &&
        <Button kind="secondary" size="md" onClick={() => onPositions("closed")}>See all</Button>}

      {sheet === "exchanges" && <ExchangesSheet pf={pf} cfg={cfg} tick={tick} busy={busy} onClose={() => setSheet(null)}
        onSweep={() => { setSheet(null); onSweep(); }} onWithdraw={v => { setSheet(null); onWithdraw(v); }} />}
      {sheet === "edit" && <EditProfileSheet address={address} me={me} fallback={handleFor(address)}
        onSaved={m => { onMe(m); setSheet(null); }} onClose={() => setSheet(null)} />}
      {sheet === "settings" && <SettingsSheet address={address} email={email} onClose={() => setSheet(null)}
        onExport={onExport} onLogout={onLogout} />}
    </div>
  );
}

/** Square-crop and shrink a photo in the browser: what's uploaded is a ~256 px JPEG. */
async function shrink(file: File, px = 256): Promise<string> {
  const img = await createImageBitmap(file);
  const side = Math.min(img.width, img.height);
  const c = document.createElement("canvas");
  c.width = c.height = px;
  c.getContext("2d")!.drawImage(img, (img.width - side) / 2, (img.height - side) / 2, side, side, 0, 0, px, px);
  img.close();
  return c.toDataURL("image/jpeg", 0.85);
}

function EditProfileSheet({ address, me, fallback, onSaved, onClose }:
  { address: string; me: Me; fallback: string; onSaved: (m: Me) => void; onClose: () => void }) {
  const [name, setName] = useState(me.username ?? "");
  const [pic, setPic] = useState<string | null>(me.avatar);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const valid = !name || /^[A-Za-z0-9_]{3,20}$/.test(name);
  const changed = name !== (me.username ?? "") || pic !== me.avatar;
  const pick = async (f?: File) => {
    if (!f) return;
    setErr(null);
    try { setPic(await shrink(f)); } catch { setErr("That file isn't a picture we can read."); }
  };
  const save = async () => {
    setBusy(true); setErr(null);
    try {
      const body: Record<string, string> = {};
      if (name !== (me.username ?? "")) body.username = name;
      if (pic !== me.avatar) body.avatar = pic ?? "";
      const d = await api<{ user: Me }>("/me/profile", body);
      onSaved({ username: d.user.username ?? null, avatar: d.user.avatar ?? null });
    } catch (e: any) { setErr(e.message); setBusy(false); }
  };
  return (
    <Sheet title="Edit profile" onClose={onClose}>
      <div className="edit-profile-pic">
        <label className="pavatar-edit" aria-label="Choose a picture">
          <ProfileAvatar address={address} src={pic} size={96} />
          <span className="pavatar-pen"><Ic.edit size={16} /></span>
          <input type="file" accept="image/*" hidden onChange={e => { pick(e.target.files?.[0]); e.target.value = ""; }} />
        </label>
        {pic && <button className="link-btn muted" onClick={() => setPic(null)}>Remove picture</button>}
      </div>
      <label className="field edit-profile-field">
        <span className="muted small">Username</span>
        <div className="field-box"><span className="field-prefix">@</span>
          <input value={name} placeholder={fallback} maxLength={20} autoCapitalize="none" autoComplete="off"
            spellCheck={false} onChange={e => setName(e.target.value.replace(/[^A-Za-z0-9_]/g, ""))} /></div>
        <span className={`small ${valid ? "muted" : "down"}`}>
          {valid ? "3-20 letters, numbers or _. Leave empty to use " + fallback + "." : "Use at least 3 characters."}</span>
      </label>
      {err && <div className="job-err small">{err}</div>}
      <Button disabled={!changed || !valid || busy} onClick={save}>{busy ? "Saving…" : "Save"}</Button>
    </Sheet>
  );
}

const EmptyLine = ({ text }: { text: string }) => <div className="empty-line">{text}</div>;
const holdText = (s: number) => s < 3600 ? `${Math.max(1, Math.round(s / 60))}m` : s < 172800
  ? `${Math.floor(s / 3600)}h ${Math.round(s % 3600 / 60)}m` : `${Math.round(s / 86400)}d`;

/** Account value over time, from the server's snapshots, with the live value as the last point. */
function EquityChart({ equity, onJoined }: { equity: number | null; onJoined: (t: number) => void }) {
  const [range, setRange] = useState<Range>("24h");
  const [pts, setPts] = useState<[number, number][]>([]);
  useEffect(() => {
    api<{ points: [number, number][]; joined: number }>(`/equity?range=${range}`)
      .then(d => { setPts(d.points); onJoined(d.joined); }).catch(() => {});
  }, [range]);
  const data = useMemo(() => {
    const now = Math.floor(Date.now() / 1000);
    const all = equity != null ? [...pts.filter(p => p[0] < now - 30), [now, equity] as [number, number]] : pts;
    if (all.length === 1) all.unshift([all[0][0] - 3600, all[0][1]]);
    return all;
  }, [pts, equity]);
  const change = data.length > 1 ? data[data.length - 1][1] - data[0][1] : 0;
  const up = change >= 0;
  const W = 400, H = 200, PAD = 22;
  const path = useMemo(() => {
    if (data.length < 2) return null;
    const t0 = data[0][0], t1 = data[data.length - 1][0] || t0 + 1;
    const vs = data.map(d => d[1]), lo = Math.min(...vs), hi = Math.max(...vs);
    const y = (v: number) => hi - lo < 1e-9 ? H * 0.55 : PAD + (1 - (v - lo) / (hi - lo)) * (H - 2 * PAD);
    const pts = data.map(([t, v]) => [((t - t0) / (t1 - t0 || 1)) * W, y(v)] as const);
    const line = pts.map(([x, yy], i) => `${i ? "L" : "M"}${x.toFixed(1)},${yy.toFixed(1)}`).join(" ");
    return { line, area: `${line} L${W},${H} L0,${H} Z`, end: pts[pts.length - 1] };
  }, [data]);
  const color = `var(${up ? "--up" : "--down"})`;
  return (
    <div className="eq">
      <div className="eq-head">
        <div>
          <div className="eq-val"><Balance value={equity} /></div>
          <div className={up ? "up" : "down"}>{signedUsd(change)} <span className="muted">{range === "all" ? "all time" : range}</span></div>
        </div>
        <div className="ranges mini">
          {(["24h", "7d", "30d", "all"] as Range[]).map(r => <button key={r} className={r === range ? "on" : ""} onClick={() => setRange(r)}>
            {r === "all" ? "All" : r}</button>)}
        </div>
      </div>
      <div className="eq-chart">
        {path && <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" aria-hidden>
          <defs><linearGradient id="eqfill" x1="0" x2="0" y1="0" y2="1">
            <stop offset="0" stopColor={color} stopOpacity=".18" /><stop offset="1" stopColor={color} stopOpacity="0" /></linearGradient></defs>
          <path d={path.area} fill="url(#eqfill)" />
          <path d={path.line} fill="none" stroke={color} strokeWidth="3" vectorEffect="non-scaling-stroke" strokeLinejoin="round" strokeLinecap="round" />
        </svg>}
        {path && <i className="eq-dot" style={{ left: `calc(${(path.end[0] / W) * 100}% - 9px)`, top: `calc(${(path.end[1] / H) * 100}% - 9px)`, background: color }} />}
      </div>
    </div>
  );
}

export function DepositSheet({ cfg, address, onClose, onFaucet }:
  { cfg: Config; address: string; onClose: () => void; onFaucet: () => Promise<void> }) {
  const [step, setStep] = useState<"pick" | "crypto" | "exchange">("pick");
  if (step !== "pick") return <ReceiveSheet address={address} fromExchange={step === "exchange"} onBack={() => setStep("pick")} onClose={onClose} />;
  return (
    <Sheet title="Deposit with" onClose={onClose}>
      <div className="opts">
        {cfg.mode === "paper" && <OptionCard title="Practice cash" tag="Practice" detail="Add $1,000 of pretend money to try things out"
          icon={<Ic.flask size={28} />} onClick={async () => { await onFaucet(); onClose(); }} />}
        <OptionCard title="Crypto" detail="Receive USDC from a crypto wallet" icon={<Ic.qr size={28} />} onClick={() => setStep("crypto")} />
        <OptionCard title="Exchanges and apps" detail="Withdraw USDC from Coinbase, Binance, Kraken"
          icon={<span className="app-icons"><i style={{ background: "#0052ff" }}>C</i><i style={{ background: "#f0b90b", color: "#111" }}>B</i></span>}
          onClick={() => setStep("exchange")} />
        <OptionCard title="Debit card" tag="Soon" detail="Buy USDC with a card" icon={<Ic.card size={28} />} disabled />
      </div>
    </Sheet>
  );
}

function ReceiveSheet({ address, fromExchange, onBack, onClose }:
  { address: string; fromExchange: boolean; onBack: () => void; onClose: () => void }) {
  const [qr, setQr] = useState<string | null>(null);
  const copy = useCopy();
  useEffect(() => {
    QRCode.toDataURL(address, { margin: 0, width: 440, color: { dark: "#121212", light: "#00000000" }, errorCorrectionLevel: "M" })
      .then(setQr).catch(() => {});
  }, [address]);
  return (
    <Sheet title="Deposit crypto" onBack={onBack} onClose={onClose}
      subtitle={<>Send <b className="usdc"><i>$</i>USDC</b> on the <b>Arbitrum</b> network.<br />
        {fromExchange ? "In your exchange, choose Withdraw → USDC → Arbitrum One." : "It shows up as cash in about a minute."}</>}>
      <div className="qr-box">{qr ? <img src={qr} alt="Wallet address QR code" /> : <div className="qr-ph" />}</div>
      <div className="addr-text">{address}</div>
      <Button kind="secondary" size="md" className="center-btn" onClick={() => copy(address)}><Ic.copy size={20} />Copy wallet address</Button>
      <p className="sheet-fine">Only send USDC on Arbitrum. Other tokens or networks won't arrive.</p>
    </Sheet>
  );
}

function ExchangesSheet({ pf, cfg, tick, busy, onClose, onSweep, onWithdraw }:
  { pf: Portfolio | null; cfg: Config; tick: number; busy: boolean; onClose: () => void;
    onSweep: () => void; onWithdraw: (v: string) => void }) {
  const [details, setDetails] = useState(false);
  const venues = pf ? Object.values(pf.venues).filter(v => v.exists || v.equity > 0) : [];
  const parked = Object.entries(pf?.parked ?? {}).filter(([, x]) => x >= 0.01);
  const exitTxt = (e?: ExitEst) => e ? `${e.fee < 0.005 ? "<$0.01" : usd(e.fee)} fee · ${eta(e.eta_s)} to cash` : null;
  const exitList = [...venues.filter(v => v.free > 1.5).map(v => pf?.exits?.[v.venue]),
    ...parked.filter(([, x]) => x >= 1).map(([id]) => pf?.parked_exits?.[id])].filter(Boolean) as ExitEst[];
  const sweepFee = exitList.reduce((s, e) => s + e.fee, 0);
  const sweepEta = exitList.reduce((m, e) => Math.max(m, e.eta_s), 0);   // all exchanges move at once
  // what the server actually sends: all free money on each exchange worth moving (> $1.50)
  const sweepable = venues.reduce((s, v) => s + (v.free > 1.5 ? v.free : 0), 0)
    + parked.reduce((s, [, x]) => s + (x >= 1 ? x : 0), 0);
  return (
    <Sheet title="Your money" onClose={onClose} tall>
      <div className="money-rows">
        <div className="money-row"><span className="cash-ic sm"><Ic.dollar size={20} /></span><span>Cash</span><b>{usd(pf?.cash)}</b></div>
        {pf && pf.in_transit > 0.005 && <div className="money-row"><span className="cash-ic sm"><Ic.swap size={20} /></span><span>Moving</span><b className="warn">{usd(pf.in_transit)}</b></div>}
        {venues.map(v => (
          <div key={v.venue} className="money-row">
            <span className="vlogo sm"><VenueIcon venue={v.venue} size={22} /></span>
            <span>{v.name}<em className="muted">{v.free > 0.005 ? `${usd(v.free)} free` : "in use"}</em>
              {v.free > 1.5 && pf?.exits?.[v.venue] && <em className="muted exit-est">{exitTxt(pf.exits[v.venue])}</em>}</span>
            <b>{usd(v.equity)}</b>
            {v.free > 1.5 && <button className="row-act" disabled={busy} onClick={() => onWithdraw(v.venue)}>Move to cash</button>}
          </div>))}
        {parked.map(([id, amt]) => {
          const vi = cfg.venues.find(x => x.id === id);
          return (
            <div key={id + "-parked"} className="money-row">
              <span className="vlogo sm"><VenueIcon venue={id} size={22} /></span>
              <span>{vi?.chain ?? "Wallet"} wallet<em className="muted">waiting to reach {vi?.name ?? id}</em>
                {amt >= 1 && pf?.parked_exits?.[id] && <em className="muted exit-est">{exitTxt(pf.parked_exits[id])}</em>}</span>
              <b>{usd(amt)}</b>
              {amt >= 1 && <button className="row-act" disabled={busy} onClick={() => onWithdraw(id)}>Move to cash</button>}
            </div>);
        })}
      </div>
      <p className="sheet-fine left">Money you trade with sits in your own account on each exchange. Free money there can move back to cash any time.</p>
      {sweepable > 0 && <Button disabled={busy} onClick={onSweep}>Move {usd(sweepable)} to cash</Button>}
      {sweepable > 0 && exitList.length > 0 && <p className="sheet-fine">
        About {sweepFee < 0.005 ? "<$0.01" : usd(sweepFee)} in fees · {eta(sweepEta)} total</p>}
      <button className="link-btn muted details-toggle" onClick={() => setDetails(d => !d)}>
        {details ? "Hide" : "Show"} transfers and orders <Ic.updown size={16} /></button>
      {details && <UnderTheHood pf={pf} cfg={cfg} tick={tick} onWithdraw={onWithdraw} />}
    </Sheet>
  );
}

function SettingsSheet({ address, email, onClose, onExport, onLogout }:
  { address: string; email: string | null; onClose: () => void; onExport?: () => void; onLogout: () => void }) {
  const copy = useCopy();
  return (
    <Sheet title="Settings" onClose={onClose}>
      <div className="set-list">
        {email && <div className="set-row"><Ic.mail size={22} /><span>{email}</span></div>}
        <button className="set-row" onClick={() => copy(address)}><Ic.wallet size={22} />
          <span>Wallet <em className="muted">{address.slice(0, 6)}…{address.slice(-4)}</em></span><Ic.copy size={18} className="muted" /></button>
        {onExport && <button className="set-row" onClick={onExport}><Ic.key size={22} /><span>Export private key</span><Ic.back size={18} className="muted flip" /></button>}
        <button className="set-row danger" onClick={onLogout}><Ic.logout size={22} /><span>Sign out</span></button>
      </div>
      <p className="sheet-fine left">Your money stays in your own wallet and your own exchange accounts. The app can place trades for you but can never withdraw.</p>
    </Sheet>
  );
}
