import "./landing.css";
import { logoBg } from "../logoTone";
import { initAnalytics, pageView, track } from "../analytics";

type Venue = { id: string; name: string; chain: string; live: boolean; open?: boolean };
type Route = { venue: string; name: string; price: number; fee: number; cost: number };
type Compare = { asset: string; size: number; side: string; routes: Route[] };
type Market = { asset: string; category: string; price: number; change_24h: number | null; volume_24h: number; venues: { venue: string }[] };

const $ = <T extends Element = HTMLElement>(s: string) => document.querySelector(s) as T;
const color = (v: string) => getComputedStyle(document.documentElement).getPropertyValue(`--m-${v}`).trim() || "#5d5d5d";
const usd = (x: number, d = 2) => "$" + x.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const px = (x: number) => x >= 1000 ? x.toLocaleString("en-US", { maximumFractionDigits: x >= 100000 ? 0 : 2 })
  : x >= 1 ? x.toFixed(x >= 100 ? 2 : 3) : x.toPrecision(4);
const get = async <T>(path: string): Promise<T> => { const r = await fetch(path); if (!r.ok) throw new Error(String(r.status)); return r.json(); };
const esc = (s: string) => s.replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]!));
const SVG_ICONS = new Set(["lighter", "perpl"]);
const icon = (v: string) => `/venues/${v}.${SVG_ICONS.has(v) ? "svg" : "png"}`;
const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;

let venues: Venue[] = [];
let bestVenue = "";

// ---------------------------------------------------------------- split-flap board
const NAME_W = 11, PX_W = 9, COST_W = 7;
const GLYPHS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789$+.";
const pad = (s: string, w: number, right = false) => {
  s = s.toUpperCase().slice(0, w);
  return right ? s.padStart(w, " ") : s.padEnd(w, " ");
};
const delta = (x: number) => {
  if (x < 10) return "+$" + x.toFixed(3).slice(0, 5);
  if (x < 1000) return "+$" + x.toFixed(x < 100 ? 2 : 0);
  return "+$" + (x / 1000).toFixed(1) + "K";
};

function flapGroup(cls: string, w: number) {
  return `<span class="flaps ${cls}">${'<span class="flap"> </span>'.repeat(w)}</span>`;
}
const timers = new WeakMap<Element, number>();
function setFlap(el: HTMLElement, ch: string) {
  const target = ch === " " ? " " : ch;
  if (el.textContent === target) return;
  clearTimeout(timers.get(el));
  if (calm) { el.textContent = target; return; }
  let steps = 2 + Math.floor(Math.random() * 3);
  const tick = () => {
    el.classList.remove("go"); void el.offsetWidth; el.classList.add("go");
    if (steps-- <= 0) { el.textContent = target; return; }
    el.textContent = GLYPHS[Math.floor(Math.random() * GLYPHS.length)];
    timers.set(el, window.setTimeout(tick, 70));
  };
  timers.set(el, window.setTimeout(tick, Math.random() * 180));
}
function setFlaps(group: Element, text: string) {
  group.querySelectorAll<HTMLElement>(".flap").forEach((el, i) => setFlap(el, text[i] ?? " "));
}

function renderBoard(c: Compare) {
  const rows = c.routes;
  const ol = $("#r-rows");
  if (!rows.length) {
    ol.innerHTML = `<li class="board-empty">No exchange can fill this size right now.</li>`;
    $("#r-foot").innerHTML = "&nbsp;"; return;
  }
  if (ol.children.length !== rows.length || ol.querySelector(".board-empty")) {
    ol.innerHTML = rows.map(() => `<li class="brow"><img class="vlogo" alt="" />${flapGroup("name", NAME_W)}${flapGroup("px", PX_W)}${flapGroup("cost", COST_W)}</li>`).join("");
  }
  const best = rows[0];
  [...ol.children].forEach((li, i) => {
    const r = rows[i];
    li.classList.toggle("best", i === 0);
    (li as HTMLElement).style.setProperty("--c", color(r.venue));
    const img = li.querySelector("img")!;
    if (img.dataset.v !== r.venue) { img.dataset.v = r.venue; img.src = icon(r.venue); }
    setFlaps(li.querySelector(".name")!, pad(r.name, NAME_W));
    setFlaps(li.querySelector(".px")!, pad(px(r.price), PX_W, true));
    setFlaps(li.querySelector(".cost")!, pad(i === 0 ? "BEST" : delta(r.cost - best.cost), COST_W, true));
  });
  const worst = Math.max(...rows.map(r => r.cost)), save = worst - best.cost;
  $("#r-foot").innerHTML = rows.length > 1
    ? `Routing to <b>${esc(best.name)}</b>. ${save >= 0.01 ? `<span class="save">${usd(save, save < 1 ? 3 : 2)} cheaper</span> than the priciest.` : "Neck and neck right now."}`
    : `Only <b>${esc(best.name)}</b> can fill this one right now.`;
  if (best.venue !== bestVenue) { bestVenue = best.venue; highlightMap(); }
}

// ---------------------------------------------------------------- live data loop
const state = { asset: "BTC", side: "buy", size: 1000 };
let timer: number | undefined, seq = 0;

async function refresh() {
  const my = ++seq;
  try {
    const c = await get<Compare>(`/api/compare/${encodeURIComponent(state.asset)}?size=${state.size}&side=${state.side}`);
    if (my === seq) renderBoard(c);
  } catch {
    if (my === seq) $("#r-foot").textContent = "Couldn't reach the exchanges. Retrying…";
  }
}
function restart() {
  $("#r-size").textContent = state.size >= 1000 ? `$${state.size / 1000}K` : `$${state.size}`;
  $("#r-asset").textContent = state.asset;
  const s = $("#r-side"); s.textContent = state.side === "buy" ? "LONG" : "SHORT"; s.className = state.side === "buy" ? "up" : "down";
  clearInterval(timer);
  refresh();
  timer = window.setInterval(() => { if (document.visibilityState === "visible") refresh(); }, 5000);
}
function bindToggles(sel: string, attr: string, set: (v: string) => void) {
  $(sel).addEventListener("click", e => {
    const b = (e.target as HTMLElement).closest("button"); if (!b) return;
    $(sel).querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b));
    set(b.dataset[attr]!); restart();
  });
}
function clock() {
  const d = new Date(), t = [d.getHours(), d.getMinutes(), d.getSeconds()].map(n => String(n).padStart(2, "0")).join(":");
  $("#clock").textContent = t;
}

// ---------------------------------------------------------------- exchanges
async function loadVenues() {
  try { venues = (await get<{ venues: Venue[] }>("/api/config")).venues.filter(v => v.live); } catch { return; }
  document.querySelectorAll("[data-venue-count]").forEach(el => { el.textContent = String(venues.length); });
  drawMap();
}

// ---------------------------------------------------------------- metro map
let mapW = 0;
function drawMap() {
  const host = $("#metro");
  const W = Math.max(320, Math.round(host.clientWidth));
  if (!venues.length || W === mapW) return;
  mapW = W;
  const small = W < 600;
  const R = small ? 12 : 16;
  const n = venues.length, rowH = small ? 36 : 48, top = 34, g = 10;
  // money flows left to right: your cash -> Anyliquid -> every exchange
  const ox = 26, hx = Math.round(W * (small ? 0.26 : 0.36)), sx = W - (small ? 112 : 180);
  const hy = top + ((n - 1) * rowH) / 2, H = top * 2 + (n - 1) * rowH + 40;
  const lines = venues.map((v, i) => {
    const y = top + i * rowH, hyi = hy + (i - (n - 1) / 2) * g, dx = Math.abs(y - hyi), x1 = hx + 30;
    return { v, y, d: `M${hx} ${hyi} H${x1} L${x1 + dx} ${y} H${sx}`, hyi };
  });
  const span = (n - 1) * g;
  host.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Your money routed through Anyliquid to every exchange">
    ${lines.map(l => `<path class="ln" data-v="${l.v.id}" d="${l.d}" stroke="${color(l.v.id)}" />`).join("")}
    <path class="trunk" d="M${ox} ${hy} H${hx}" />
    <defs><clipPath id="st-clip" clipPathUnits="objectBoundingBox"><circle cx=".5" cy=".5" r=".5" /></clipPath></defs>
    ${lines.map(l => `<circle class="st" cx="${sx}" cy="${l.y}" r="${R}" />
      <image href="${icon(l.v.id)}" x="${sx - R + 3}" y="${l.y - R + 3}" width="${2 * R - 6}" height="${2 * R - 6}" clip-path="url(#st-clip)" />
      <text class="lbl" data-v="${l.v.id}" x="${sx + R + (small ? 8 : 12)}" y="${l.y + (small ? 5 : 7)}" style="font-size:${small ? 15 : 19}px">${esc(l.v.name)}</text>`).join("")}
    <rect class="hub" x="${hx - 16}" y="${hy - span / 2 - 16}" width="32" height="${span + 32}" rx="16" />
    ${small ? "" : `<text class="tag" x="${hx}" y="${hy - span / 2 - 28}" text-anchor="middle">Anyliquid</text>`}
    <circle class="hub" cx="${ox}" cy="${hy}" r="${small ? 12 : 15}" style="fill:var(--sign)" />
    <text class="lbl" x="${ox - (small ? 12 : 15)}" y="${small ? hy - span / 2 - 30 : hy - 48}" style="font-size:${small ? 16 : 22}px">Your money</text>
    <text class="tag" id="map-now" x="${ox - (small ? 12 : 15)}" y="${H - 6}"></text>
    ${calm ? "" : lines.map((l, i) => `<circle class="train" r="${small ? 5 : 6.5}">
      <animateMotion dur="${(3.6 + (i % 4) * 0.5).toFixed(1)}s" begin="-${(i * 0.9).toFixed(1)}s" repeatCount="indefinite" path="M${ox} ${hy} H${hx} L${hx} ${l.hyi} ${l.d.replace(/^M[^H]+/, "")}" />
    </circle>`).join("")}
  </svg>`;
  highlightMap();
}
function highlightMap() {
  if (!bestVenue) return;
  document.querySelectorAll<SVGElement>("#metro [data-v]").forEach(el => el.classList.toggle("dim", el.dataset.v !== bestVenue));
  const best = venues.find(v => v.id === bestVenue);
  const now = document.getElementById("map-now");
  if (now && best) now.textContent = `Now routing ${state.asset} → ${best.name}`;
}

// ---------------------------------------------------------------- markets
async function loadMarkets() {
  let assets: Market[] = [];
  try { assets = (await get<{ assets: Market[] }>("/api/markets")).assets; } catch { /* board still works with BTC */ }
  const live = new Set(venues.map(v => v.id));
  const multi = (a: Market) => a.venues.filter(v => live.has(v.venue)).length;
  const want = ["BTC", "ETH", "SOL", "HYPE", "GOLD", "NVDA"];
  const picks = want.map(k => assets.find(a => a.asset === k)).filter((a): a is Market => !!a && multi(a) >= 2).slice(0, 5);
  const chips = picks.length ? picks.map(a => a.asset) : ["BTC"];
  $("#r-assets").innerHTML = chips.map(a => `<button class="${a === state.asset ? "on" : ""}" data-asset="${esc(a)}">
    <img src="/api/logo/${encodeURIComponent(a)}" alt="" />${esc(a)}</button>`).join("");
  bindToggles("#r-assets", "asset", v => { state.asset = v; });
  document.querySelectorAll<HTMLImageElement>("#r-assets img").forEach(i => {
    const set = () => { i.style.background = logoBg(i); };
    if (i.complete && i.naturalWidth) set(); else i.addEventListener("load", set, { once: true });
  });

  const btc = assets.find(a => a.asset === "BTC");
  if (btc) document.querySelectorAll("[data-btc-px]").forEach(el => { el.textContent = px(btc.price); });

  const top = [...assets].sort((a, b) => b.volume_24h - a.volume_24h).slice(0, 24);
  const item = (a: Market) => {
    const ch = a.change_24h ?? 0;                 // the API gives percent
    return `<span>${esc(a.asset)} ${px(a.price)} <em class="${ch >= 0 ? "up" : "down"}">${ch >= 0 ? "▲" : "▼"}${Math.abs(ch).toFixed(2)}%</em></span>`;
  };
  const html = top.map(item).join("");
  if (!html) return;
  const track = $("#ticker");
  track.innerHTML = html + html;                    // doubled for a seamless loop
  // Safari measures the -50% scroll once, when the animation starts: wait for content and font
  try { await document.fonts.ready; } catch { /* old browsers */ }
  track.classList.remove("run"); void track.offsetWidth;
  requestAnimationFrame(() => track.classList.add("run"));
}

// ---------------------------------------------------------------- boot
bindToggles("#r-sides", "side", v => { state.side = v; });
bindToggles("#r-sizes", "size", v => { state.size = Number(v); });
clock(); setInterval(clock, 1000);
restart();
loadVenues().then(loadMarkets);
let rz: number | undefined;
addEventListener("resize", () => { clearTimeout(rz); rz = window.setTimeout(drawMap, 150); });

// ---- the app lives on its own domain --------------------------------------
// In production this page is www.anyliquid.xyz/ and the app is app.anyliquid.xyz
// (server: main.HostRouting). Elsewhere (localhost) the app is at / on this host.
const site = location.hostname.replace(/^www\./, "");
const APP_URL = site === "anyliquid.xyz" ? `https://app.${site}/` : "/";
document.querySelectorAll<HTMLAnchorElement>("a.sign-btn").forEach(a => { a.href = APP_URL; });
if (APP_URL !== "/") document.querySelectorAll<HTMLAnchorElement>("a.brand").forEach(a => { a.href = "/"; });

// ---- analytics -----------------------------------------------------------
initAnalytics();
pageView(location.pathname);
document.querySelectorAll<HTMLAnchorElement>("a.sign-btn").forEach((a, i) =>
  a.addEventListener("click", () => track("cta_click", { where: a.closest("header") ? "nav" : i <= 1 ? "hero" : "footer" })));
