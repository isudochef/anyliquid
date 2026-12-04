import "./landing.css";

type Venue = { id: string; name: string; chain: string; live: boolean; open?: boolean };
type Route = { venue: string; name: string; price: number; fee: number; cost: number };
type Compare = { asset: string; size: number; side: string; routes: Route[] };
type Market = { asset: string; category: string; price: number; change_24h: number | null; volume_24h: number; venues: { venue: string }[] };

const $ = <T extends Element = HTMLElement>(s: string) => document.querySelector(s) as T;
const color = (v: string) => getComputedStyle(document.documentElement).getPropertyValue(`--v-${v}`).trim() || "#8b8b97";
const usd = (x: number, d = 2) => "$" + x.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const px = (x: number) => x >= 1000 ? x.toLocaleString("en-US", { maximumFractionDigits: 2 })
  : x >= 1 ? x.toFixed(x >= 100 ? 2 : 3) : x.toPrecision(4);
const get = async <T>(path: string): Promise<T> => { const r = await fetch(path); if (!r.ok) throw new Error(String(r.status)); return r.json(); };
const SVG_ICONS = new Set(["lighter", "perpl"]);
const icon = (v: string) => `/venues/${v}.${SVG_ICONS.has(v) ? "svg" : "png"}`;
const esc = (s: string) => s.replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]!));

let venues: Venue[] = [];

// ---------------------------------------------------------------- exchanges
async function loadVenues() {
  try { venues = (await get<{ venues: Venue[] }>("/api/config")).venues; } catch { return; }
  // only exchanges any new account can trade on count as live; the rest show as "soon"
  const live = venues.filter(v => v.open);
  const soon = venues.length - live.length;
  document.querySelectorAll("[data-venue-count]").forEach(el => { el.textContent = String(live.length); });
  document.querySelectorAll("[data-venue-soon]").forEach(el => { el.textContent = soon > 0 ? ` · ${soon} more coming` : ""; });
  document.querySelectorAll("[data-venue-list]").forEach(el => { el.textContent = live.slice(0, 3).map(v => v.name).join(", "); });
  $("#venue-strip").innerHTML = venues.map(v => `
    <span class="venue ${v.open ? "" : "soon"}" style="--c:${color(v.id)}">
      <img src="${icon(v.id)}" alt="" loading="lazy" /> ${esc(v.name)} ${v.open ? "<i></i>" : "<em>soon</em>"}
    </span>`).join("");
  $("#chores").innerHTML = venues.filter(v => v.id !== "katana" || v.live).map(v => `
    <li><img src="${icon(v.id)}" alt="" loading="lazy" /><b>${esc(v.name)}</b>
      <span>Bridge to ${esc(v.chain)}, deposit, check price</span></li>`).join("");
  drawFinalLines(live.map(v => v.id));
}

// ---------------------------------------------------------------- live router
const state = { asset: "BTC", side: "buy", size: 1000 };
let timer: number | undefined, seq = 0;

function renderRoutes(c: Compare) {
  const rows = c.routes;
  const ol = $("#r-rows");
  if (!rows.length) { ol.innerHTML = `<li class="routes-empty">No exchange can fill this size right now.</li>`; $("#r-foot").innerHTML = "&nbsp;"; return; }
  const worst = Math.max(...rows.map(r => r.cost)), best = rows[0];
  const fresh = ol.dataset.key !== `${c.asset}|${c.side}|${c.size}`;
  ol.dataset.key = `${c.asset}|${c.side}|${c.size}`;
  ol.innerHTML = rows.map((r, i) => {
    const w = worst > 0 ? 18 + 82 * (r.cost / worst) : 18;
    const extra = i === 0 ? `fees ${usd(r.fee, r.fee < 1 ? 3 : 2)}` : `+${usd(r.cost - best.cost, r.cost - best.cost < 1 ? 3 : 2)}`;
    return `<li class="route ${i === 0 ? "best" : ""}" style="--c:${color(r.venue)};${fresh ? `animation-delay:${i * 60}ms` : "animation:none"}">
      <span class="route-bar" style="--w:${w}%"></span>
      <img src="${icon(r.venue)}" alt="" />
      <span class="route-name">${esc(r.name)} ${i === 0 ? '<span class="badge">Best</span>' : ""}</span>
      <span class="route-cost">${extra}<small>@ ${px(r.price)}</small></span>
    </li>`;
  }).join("");
  const save = worst - best.cost;
  $("#r-foot").innerHTML = rows.length > 1
    ? `Anyliquid sends this to <b>${esc(best.name)}</b>. ${save >= 0.01 ? `<span class="save">${usd(save, save < 1 ? 3 : 2)} cheaper</span> than the most expensive option.` : "Prices are neck and neck right now."}`
    : `Only <b>${esc(best.name)}</b> can fill this one right now.`;
}

async function refresh() {
  const my = ++seq;
  try {
    const c = await get<Compare>(`/api/compare/${encodeURIComponent(state.asset)}?size=${state.size}&side=${state.side}`);
    if (my === seq) renderRoutes(c);
  } catch {
    if (my === seq) $("#r-rows").innerHTML = `<li class="routes-empty">Couldn't reach the exchanges. Retrying…</li>`;
  }
}
function restart() {
  $("#r-size").textContent = state.size >= 1000 ? `$${state.size / 1000}k` : `$${state.size}`;
  $("#r-asset").textContent = state.asset;
  const s = $("#r-side"); s.textContent = state.side === "buy" ? "long" : "short"; s.className = state.side === "buy" ? "up" : "down";
  clearInterval(timer);
  refresh();
  timer = window.setInterval(() => { if (document.visibilityState === "visible") refresh(); }, 5000);
}

function bindSeg(sel: string, attr: string, set: (v: string) => void) {
  $(sel).addEventListener("click", e => {
    const b = (e.target as HTMLElement).closest("button"); if (!b) return;
    $(sel).querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b));
    set(b.dataset[attr]!); restart();
  });
}

async function loadMarkets() {
  let assets: Market[] = [];
  try { assets = (await get<{ assets: Market[] }>("/api/markets")).assets; } catch { /* hero still works with BTC */ }
  const live = new Set(venues.filter(v => v.open).map(v => v.id));
  const multi = (a: Market) => a.venues.filter(v => live.has(v.venue)).length;
  const want = ["BTC", "ETH", "SOL", "HYPE", "GOLD", "NVDA"];
  const picks = want.map(k => assets.find(a => a.asset === k)).filter((a): a is Market => !!a && multi(a) >= 2).slice(0, 5);
  const chips = (picks.length ? picks.map(a => a.asset) : ["BTC"]);
  $("#r-assets").innerHTML = chips.map(a => `<button class="chip ${a === state.asset ? "on" : ""}" data-asset="${esc(a)}">
    <img src="/api/logo/${encodeURIComponent(a)}" alt="" />${esc(a)}</button>`).join("");
  $("#r-assets").addEventListener("click", e => {
    const b = (e.target as HTMLElement).closest("button"); if (!b) return;
    $("#r-assets").querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b));
    state.asset = b.dataset.asset!; restart();
  });

  const btc = assets.find(a => a.asset === "BTC");
  if (btc) document.querySelectorAll("[data-btc-px]").forEach(el => { el.textContent = px(btc.price); });

  // ticker: the busiest markets, crypto and stocks mixed
  const top = [...assets].sort((a, b) => b.volume_24h - a.volume_24h).slice(0, 24);
  const item = (a: Market) => {
    const ch = (a.change_24h ?? 0) / 100;        // the API gives percent
    return `<span class="tk"><img src="/api/logo/${encodeURIComponent(a.asset)}" alt="" loading="lazy" /><b>${esc(a.asset)}</b>
      <span>${px(a.price)}</span><em class="${ch >= 0 ? "up" : "down"}">${ch >= 0 ? "+" : ""}${(ch * 100).toFixed(2)}%</em></span>`;
  };
  const html = top.map(item).join("");
  $("#ticker").innerHTML = html + html;          // doubled for a seamless loop
}

// ---------------------------------------------------------------- line art
function drawFinalLines(ids: string[]) {
  const svg = $<SVGSVGElement>(".final-lines");
  const n = ids.length;
  svg.innerHTML = ids.map((id, i) => {
    const x0 = (600 / (n + 1)) * (i + 1);
    return `<path d="M${x0} 0 C ${x0} 90, 300 70, 300 160" stroke="${color(id)}" />`;
  }).join("");
}

// ---------------------------------------------------------------- boot
bindSeg("#r-sides", "side", v => { state.side = v; });
bindSeg("#r-sizes", "size", v => { state.size = Number(v); });
restart();
loadVenues().then(loadMarkets);
