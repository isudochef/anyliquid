import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { pageView, track } from "./analytics";
import { api, type AssetRow, type Config, type Job, type Me, type Portfolio } from "./api";
import { b64, type Wallet } from "./wallet";
import { Home, Search, type Tradable } from "./components/Home";
import { AssetScreen } from "./components/AssetScreen";
import { TradeSheet } from "./components/TradeSheet";
import { DepositSheet, Profile } from "./components/Profile";
import { JobSheet } from "./components/JobSheet";
import { PositionsScreen } from "./components/Positions";
import { Ic } from "./components/Icons";
import { ProfileAvatar } from "./components/ui";
import { PositionSheet, type SheetTarget } from "./components/PositionSheet";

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
      try { j = await api<Job>(`/jobs/${job.id}`); } catch (e: any) {
        if (String(e?.message).includes("not found")) {   // server lost it (restart): stop polling
          setJob(prev => prev && { ...prev, status: "failed", action: null,
            error: "Lost track of this job (the server restarted). Your money is safe; check your portfolio.",
            steps: prev.steps.map(s => s.status === "done" ? s : { ...s, status: "failed" }) });
          onSettled(); return;
        }
        setTimeout(tick, 1000); return;
      }
      if (stop) return;
      setJob(j);
      if (j.status === "action_required" && j.action && j.action.kind !== "input") {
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

// #/  #/search  #/positions[/closed|history]  #/profile  #/asset/BTC
function useRoute() {
  const read = () => location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const on = () => { setRoute(read()); window.scrollTo(0, 0); };
    addEventListener("hashchange", on); return () => removeEventListener("hashchange", on);
  }, []);
  const go = (path: string) => { location.hash = "/" + path; };
  return { route, go };
}

function useWatchlist() {
  const [w, setW] = useState<Set<string>>(() => {
    try { return new Set(JSON.parse(localStorage.getItem("watchlist") || '["BTC","ETH"]')); } catch { return new Set(["BTC", "ETH"]); }
  });
  const toggle = (a: string) => setW(prev => {
    const n = new Set(prev); n.has(a) ? n.delete(a) : n.add(a);
    try { localStorage.setItem("watchlist", JSON.stringify([...n])); } catch { /* private mode */ }
    return n;
  });
  return { watch: w, toggle };
}

export default function App({ cfg, wallet, email, onLogout, onExport }:
  { cfg: Config; wallet: Wallet; email: string | null; onLogout: () => void; onExport?: () => void }) {
  const [markets, setMarkets] = useState<AssetRow[]>([]);
  const [pf, setPf] = useState<Portfolio | null>(null);
  const [hoodTick, setHoodTick] = useState(0);
  const [me, setMe] = useState<Me>({ username: null, avatar: null });
  useEffect(() => {
    api<{ user: Me }>("/me").then(d => setMe({ username: d.user.username ?? null, avatar: d.user.avatar ?? null }))
      .catch(() => {});
  }, []);
  const { route, go } = useRoute();
  useEffect(() => { pageView("/" + (route.filter(Boolean).join("/") || "home")); }, [route.join("/")]);
  const { watch, toggle } = useWatchlist();

  const loadPf = useCallback(() => api<Portfolio>("/portfolio").then(setPf).catch(() => {}), []);
  const queue = useRef<{ venue: string; asset: string }[]>([]);     // "Close all": one close job at a time
  const nextClose = async () => {
    const p = queue.current.shift();
    if (!p) return;
    try { setJob(await api<Job>("/close", { venue: p.venue, asset: p.asset })); }
    catch { nextClose(); }
  };
  const { job, setJob } = useJobDriver(wallet, () => {
    loadPf(); setHoodTick(t => t + 1);
    if (queue.current.length) setTimeout(nextClose, 800);
  });
  const busy = !!job && ["running", "action_required"].includes(job.status);

  useEffect(() => {
    const load = () => api<{ assets: AssetRow[] }>("/markets").then(d => setMarkets(d.assets)).catch(() => {});
    load(); const t = setInterval(load, 15000); return () => clearInterval(t);
  }, []);
  useEffect(() => { loadPf(); const t = setInterval(loadPf, 5000); return () => clearInterval(t); }, []);
  useEffect(() => {   // resume a job left running (e.g. after a reload)
    if (!job && pf?.pending_jobs?.length) setJob(pf.pending_jobs[0]);
  }, [pf?.pending_jobs?.length]);

  // Only exchanges we can actually trade on: all in paper mode, live-enabled ones in live mode.
  const enabled = useMemo(() => new Set(cfg.venues.filter(v => cfg.mode === "paper" || v.live).map(v => v.id)), [cfg]);
  const tradable: Tradable[] = useMemo(() => markets.map(m => {
    const vs = m.venues.filter(v => enabled.has(v.venue) && (!v.hip3 || cfg.hip3_live));
    return { ...m, tradable: vs.map(v => v.venue), lev: Math.max(0, ...vs.map(v => v.max_leverage)) };
  }).filter(m => m.tradable.length), [markets, enabled, cfg.hip3_live]);

  const available = (pf?.spendable ?? 0) + (pf ? Object.values(pf.venues).reduce((s, v) => s + (v.exists ? Math.max(0, v.free) : 0), 0) : 0);
  const start = (j: Job) => setJob(j);
  const closePos = async (p: { venue: string; asset: string }) => start(await api<Job>("/close", { venue: p.venue, asset: p.asset }));
  const faucet = async () => { await api("/paper/faucet", {}); loadPf(); setHoodTick(t => t + 1); };
  const [deposit, setDeposit] = useState(false);
  useEffect(() => { if (deposit) track("deposit_opened"); }, [deposit]);
  const [posSheet, setPosSheet] = useState<SheetTarget | null>(null);
  useEffect(() => { setPosSheet(null); }, [location.hash]);

  const [page0, arg] = route;
  const page = page0 === "portfolio" || page0 === "account" ? "profile" : page0;
  const asset = page === "asset" ? tradable.find(m => m.asset === arg) : null;
  const tab = ["search", "positions", "profile"].includes(page) ? page : "home";

  let body: React.ReactNode;
  if (page === "asset") {
    body = asset ? (
      <AssetScreen key={asset.asset + (route[2] ?? "")} m={asset} cfg={cfg} busy={busy}
        initialSide={route[2] === "long" ? "buy" : route[2] === "short" ? "sell" : undefined}
        positions={pf?.positions.filter(p => p.asset === asset.asset) ?? []}
        watched={watch.has(asset.asset)} onWatch={() => toggle(asset.asset)}
        onBack={() => history.length > 1 ? history.back() : go("")}
        onClose={closePos}
        renderTrade={(side, oi, live, close) => (
          <TradeSheet m={asset} side={side} cfg={cfg} available={available} oi={oi} live={live}
            onJob={start} onClose={close} onDeposit={() => { close(); setDeposit(true); }} />)} />
    ) : <div className="screen"><div className="empty">{markets.length ? `${arg} isn't tradable here.` : "Loading…"}</div></div>;
  } else if (page === "search") body = <Search markets={tradable} onOpen={a => go(`asset/${a}`)} />;
  else if (page === "positions") body = <PositionsScreen key={arg ?? "open"} initialTab={arg} positions={pf?.positions ?? []} cfg={cfg} busy={busy}
    onOpen={a => go(`asset/${a}`)} onClose={closePos} onPosition={setPosSheet}
    onCloseAll={ps => { queue.current = ps.map(p => ({ venue: p.venue, asset: p.asset })); nextClose(); }} />;
  else if (page === "profile") body = <Profile cfg={cfg} address={wallet.address} email={email} pf={pf} tick={hoodTick} busy={busy}
    me={me} onMe={setMe}
    onOpenAsset={a => go(`asset/${a}`)} onPositions={t => go(t ? `positions/${t}` : "positions")}
    onSweep={async () => start(await api<Job>("/withdraw", {}))}
    onWithdraw={async v => start(await api<Job>("/withdraw", { venue: v }))}
    onDeposit={() => setDeposit(true)} onExport={onExport} onLogout={onLogout} onPosition={setPosSheet} />;
  else body = <Home markets={tradable} equity={pf?.equity ?? null} watch={watch} exchanges={enabled.size}
    onOpen={a => go(`asset/${a}`)} onDeposit={() => setDeposit(true)} />;

  return (
    <div className="app">
      {body}
      {page !== "asset" && (
        <nav className="dock">
          <button className={tab === "home" ? "on" : ""} onClick={() => go("")} aria-label="Home"><Ic.home size={28} /></button>
          <button className={tab === "search" ? "on" : ""} onClick={() => go("search")} aria-label="Search"><Ic.search size={28} /></button>
          <button className={tab === "positions" ? "on" : ""} onClick={() => go("positions")} aria-label="Positions">
            <Ic.positions size={28} />{!!pf?.positions.length && <span className="count">{pf.positions.length}</span>}</button>
          <button className={`me ${tab === "profile" ? "on" : ""}`} onClick={() => go("profile")} aria-label="Profile">
            <ProfileAvatar address={wallet.address} src={me.avatar} size={34} /></button>
        </nav>)}
      {posSheet && <PositionSheet target={posSheet} positions={pf?.positions ?? []} cfg={cfg} busy={busy}
        market={tradable.find(m => m.asset === (posSheet.kind === "open" ? posSheet.asset : posSheet.c.asset))}
        onDismiss={() => setPosSheet(null)} onClosePos={p => closePos(p)} onJob={start}
        onAsset={a => { setPosSheet(null); go(`asset/${a}`); }}
        onTrade={(a, side) => { setPosSheet(null); go(`asset/${a}/${side}`); }} />}
      {deposit && <DepositSheet cfg={cfg} address={wallet.address} onClose={() => setDeposit(false)} onFaucet={faucet} />}
      {job && <JobSheet job={job} cfg={cfg} onDismiss={() => setJob(null)} />}
    </div>
  );
}
