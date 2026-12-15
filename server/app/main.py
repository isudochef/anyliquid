"""HTTP API. Run: .venv/bin/uvicorn app.main:app --port 8000"""

import asyncio
import base64
import hmac
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, candles, cash, coingecko, gasless, history, logos, maintenance, outside, rails, refill, router, tpsl
from .accounts import Accounts
from .config import settings
from .db import db
from .jobs import JobRunner, Paused
from .venues.live_feed import LiveFeed
from .venues.market_data import MarketHub
from .venues.registry import VENUES, open_to

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
for noisy in ("httpx", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

hub = MarketHub(list(VENUES))
acc = Accounts(hub)
rails.hub = hub                     # live prices for fee conversion
feed = LiveFeed(hub)
runner = JobRunner(acc)
reconciler = cash.Reconciler(acc)


@asynccontextmanager
async def lifespan(_app):
    await hub.start()
    reconciler.start(runner.active_ids)
    gas_oracle = asyncio.create_task(gasless.run_gas_oracle()) if gasless.enabled() else None
    refiller = asyncio.create_task(refill.run()) if refill.enabled() else None
    tpsl_refresh = asyncio.create_task(_refresh_tpsl()) if settings.live else None
    outside_loop = asyncio.create_task(_outside_loop()) if settings.live else None
    yield
    for t in (tpsl_refresh, outside_loop):
        if t:
            t.cancel()
    if gas_oracle:
        gas_oracle.cancel()
    if refiller:
        refiller.cancel()
    await feed.close()
    await hub.close()


async def _refresh_tpsl():
    """Every 6 h: re-place Lighter / Arcus TP/SL before its 28-day expiry (tpsl.py)."""
    while True:
        await asyncio.sleep(6 * 3600)
        if not maintenance.paused():
            try:
                await runner.refresh_tpsl()
            except Exception as e:
                logging.getLogger("tpsl").warning("refresh failed: %s", e)


def _busy_users() -> set[int]:
    return {j.user["id"] for j in runner.jobs.values() if j.status in ("running", "action_required")}


async def _sync_outside(user: dict, states: dict | None = None) -> None:
    try:
        await outside.sync(acc, _busy_users(), user, states)
    except Exception as e:
        logging.getLogger("outside").warning("sync user %s: %s", user["id"], e)


async def _outside_loop():
    """Every 2 min: record TP/SL that fired on the exchange for users who have
    some set, even if they don't open the app (outside.py)."""
    while True:
        await asyncio.sleep(120)
        for r in db.q("SELECT DISTINCT u.* FROM users u JOIN tpsl t ON t.user_id = u.id"):
            await _sync_outside(dict(r))


app = FastAPI(title="Perps Aggregator", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                   allow_methods=["*"], allow_headers=["*"])


# ---- models ----------------------------------------------------------------
class NonceReq(BaseModel):
    address: str


class LoginReq(BaseModel):
    address: str
    signature: str
    email: str | None = None
    privy_token: str | None = None


class ProfileReq(BaseModel):
    username: str | None = None      # "" clears it (back to the generated handle)
    avatar: str | None = None        # data:image/...;base64,...  ("" removes it)


class SolanaLinkReq(BaseModel):
    address: str
    signature_b64: str


class WarmReq(BaseModel):
    asset: str = Field(max_length=40)


class QuoteReq(BaseModel):
    asset: str
    side: str = Field(pattern="^(buy|sell)$")
    margin: float = Field(gt=0)
    leverage: float = Field(ge=1, le=100)
    tpsl: bool = False          # only exchanges with native TP/SL


class TradeReq(QuoteReq):
    venue: str | None = None
    tp: float | None = Field(default=None, gt=0)    # take-profit trigger price
    sl: float | None = Field(default=None, gt=0)    # stop-loss trigger price


class TpslReq(BaseModel):
    venue: str
    asset: str
    tp: float | None = Field(default=None, gt=0)    # both None: remove TP/SL
    sl: float | None = Field(default=None, gt=0)


class CloseReq(BaseModel):
    venue: str
    asset: str


class WithdrawReq(BaseModel):
    venue: str | None = None


class ActionReq(BaseModel):
    results: dict | None = None
    error: str | None = None


class FaucetReq(BaseModel):
    amount: float = Field(default=settings.paper_faucet_usd, gt=0, le=100_000)


# ---- public ----------------------------------------------------------------
@app.get("/api/config")
def config():
    return {"mode": settings.mode, "privy_app_id": settings.privy_app_id or None,
            "hub_chain": "Arbitrum", "hub_asset": "USDC",
            "venues": [{"id": v.id, "name": v.name, "chain": v.chain, "settle": v.settle,
                        "taker_bps": v.taker_bps, "live": v.live, "notes": list(v.notes),
                        "open": v.live and open_to(v.id, {"id": 0}),     # tradable by any new account
                        "tpsl": tpsl.supported(v.id, settings.live),     # native take profit / stop loss
                        "rails": {k: r.__dict__ for k, r in v.rails.items()}}
                       for v in VENUES.values()],
            "paper_time_scale": settings.paper_time_scale,
            "gasless": gasless.enabled(),
            "hip3_live": settings.hip3_live or not settings.live,
            "max_trade_usd": settings.max_trade_usd if settings.live and settings.max_trade_usd > 0 else None,
            "paused": maintenance.paused()}


@app.post("/api/auth/nonce")
def nonce(req: NonceReq):
    n = auth.new_nonce(req.address)
    return {"message": auth.login_message(req.address, n)}


@app.post("/api/auth/login")
def login(req: LoginReq):
    return auth.login(req.address, req.signature, req.email, req.privy_token)


@app.post("/api/auth/solana/nonce")
def solana_nonce(user=Depends(auth.current_user)):
    n = auth.new_nonce("sol:" + str(user["id"]))
    return {"message": auth.solana_link_message(user["address"], n)}


@app.post("/api/auth/solana")
def solana_link(req: SolanaLinkReq, user=Depends(auth.current_user)):
    """Bind the user's Privy Solana wallet (Pacifica account owner)."""
    auth.link_solana(user, req.address, req.signature_b64)
    return {"ok": True, "solana_address": req.address}


@app.get("/api/logo/{asset}")
async def logo(asset: str):
    await hub.ready.wait()
    a = hub.asset(asset)
    if not a:
        raise HTTPException(404)
    hl = a.markets.get("hyperliquid")
    got = await logos.get(a.key, hl.native if hl else None, a.category == "tradfi")
    if not got:
        raise HTTPException(404)
    body, ct = got
    return Response(body, media_type=ct, headers={
        "Cache-Control": "public, max-age=604800",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
        "X-Content-Type-Options": "nosniff"})


@app.get("/api/live/{asset}")
async def live(asset: str, request: Request, venue: str | None = None):
    """Server-sent events: order books + mark/index/OI/funding for `asset` on
    every venue listing it, pushed ~4x a second while the client is connected."""
    await hub.ready.wait()
    try:
        sub = await feed.subscribe(asset, venue)
    except KeyError:
        raise HTTPException(404, f"unknown asset {asset}")

    async def events():
        seen = -1
        try:
            while not await request.is_disconnected():
                if sub.version != seen:
                    seen = sub.version
                    yield f"data: {json.dumps(feed.snapshot(sub), default=float)}\n\n"
                else:
                    yield ": ping\n\n"
                await asyncio.sleep(0.25)
        finally:
            feed.unsubscribe(sub)
    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/candles/{asset}")
async def price_history(asset: str, interval: str = "15m", range: str = "1D",
                        before: int | None = None):
    """OHLC candles for the chart: [[unix_s, open, high, low, close, volume], ...].
    `before` (unix s): the page of older candles ending there (chart scroll-back)."""
    await hub.ready.wait()
    try:
        return await candles.get(hub, asset, interval, range, before)
    except KeyError:
        raise HTTPException(404, f"unknown asset {asset}")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@app.get("/api/ops/gas")
def ops_gas():
    """Gas wallets: balances, last refills, and whether the relayer needs a top-up."""
    r = gasless.relayer() if settings.relayer_key else None
    return {"relayer": r.address if r else None, "solana_sponsor": refill._sponsor(),
            "eth_low_below": refill.ETH_LOW, **refill.status}


@app.get("/api/markets")
async def markets():
    await hub.ready.wait()
    return {"updated_at": hub.updated_at, "assets": hub.listing()}


@app.get("/api/funding/{asset}")
async def funding(asset: str):
    """Public: funding, premium to index and open interest for `asset` on the
    exchanges we route to and on the rest of the market, with CoinGecko's spot
    price and the Solana onchain price (CoinGecko API: app/coingecko.py)."""
    await hub.ready.wait()
    out = await coingecko.board(hub, asset)
    if not out:
        raise HTTPException(404, f"unknown asset {asset}")
    return out


_compare_cache: dict[tuple, tuple[float, dict]] = {}


@app.get("/api/compare/{asset}")
async def compare(asset: str, size: float = 1000, side: str = "buy"):
    """Public (landing page): what a `size` USD market order costs on every live
    exchange right now: the fill price from its order book plus its taker fee.
    No account involved, so no deposit or bridge costs."""
    from .router import _off_price, PRICE_CHECKED
    from .venues.market_data import walk_book
    from .venues.paper import builder_fee_rate
    if side not in ("buy", "sell") or not 10 <= size <= 1_000_000:
        raise HTTPException(400, "side must be buy|sell and size 10..1,000,000")
    await hub.ready.wait()
    a = hub.asset(asset)
    if not a:
        raise HTTPException(404, f"unknown asset {asset}")
    key = (a.key, round(size), side)
    hit = _compare_cache.get(key)
    if hit and time.time() - hit[0] < 4:
        return hit[1]

    async def one(v):
        vm = a.markets[v]
        if not VENUES[v].live or not vm.mark or (v in PRICE_CHECKED and _off_price(acc, a.key, v, vm.mark)):
            return None
        try:
            book = await hub.book(v, vm.symbol)          # same freshness as a real quote
        except Exception:
            return None
        bids, asks = book["bids"], book["asks"]
        if not bids or not asks:
            return None
        mid = (bids[0][0] + asks[0][0]) / 2
        qty = size / mid
        avg, filled = walk_book(asks if side == "buy" else bids, qty)
        if not avg or filled < qty * 0.999:
            return None
        fee = size * (VENUES[v].taker_bps / 1e4 + builder_fee_rate(v))
        return {"venue": v, "name": VENUES[v].name, "price": avg, "fee": round(fee, 4), "qty": qty}

    rows = [r for r in await asyncio.gather(*[one(v) for v in a.markets]) if r]
    if rows:
        # all-in cost of the same position everywhere: price paid vs the best price, plus fees
        best_px = min(r["price"] for r in rows) if side == "buy" else max(r["price"] for r in rows)
        for r in rows:
            gap = (r["price"] - best_px) if side == "buy" else (best_px - r["price"])
            r["cost"] = round(gap * r["qty"] + r["fee"], 4)
        rows.sort(key=lambda r: r["cost"])
    out = {"asset": a.key, "size": size, "side": side, "at": time.time(), "routes": rows}
    _compare_cache[key] = (time.time(), out)
    if len(_compare_cache) > 300:
        _compare_cache.clear()
    return out


# ---- authed ----------------------------------------------------------------
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
AVATAR_RE = re.compile(r"^data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)$")
AVATAR_MAX_BYTES = 150_000            # the app sends a 256 px JPEG, ~15-40 KB


@app.post("/api/webhooks/privy")
async def privy_webhook(request: Request):
    """Privy -> Svix -> here. Verified with PRIVY_WEBHOOK_SECRET; see privy_webhook.py."""
    from . import privy_webhook
    return privy_webhook.handle(await request.body(), request.headers)


@app.post("/api/me/profile")
def update_profile(req: ProfileReq, user=Depends(auth.current_user)):
    """Username and profile picture. Only the fields sent are changed."""
    changes = {}
    if "username" in req.model_fields_set:
        name = (req.username or "").strip().lstrip("@")
        if name and not USERNAME_RE.match(name):
            raise HTTPException(400, "Use 3-20 letters, numbers or _")
        if name and db.one("SELECT id FROM users WHERE lower(username)=lower(?) AND id<>?", (name, user["id"])):
            raise HTTPException(409, "That username is taken")
        changes["username"] = name or None
    if "avatar" in req.model_fields_set:
        pic = req.avatar or ""
        if pic:
            m = AVATAR_RE.match(pic)
            try:
                raw = base64.b64decode(m.group(2), validate=True) if m else b""
            except ValueError:
                raw = b""
            if not raw:
                raise HTTPException(400, "That picture couldn't be read")
            if len(raw) > AVATAR_MAX_BYTES:
                raise HTTPException(400, "That picture is too big")
        changes["avatar"] = pic or None
    if changes:
        try:
            db.x(f"UPDATE users SET {', '.join(k + '=?' for k in changes)} WHERE id=?",
                 (*changes.values(), user["id"]))
        except Exception as e:           # unique index: two people grabbing the same name at once
            if "UNIQUE" in str(e):
                raise HTTPException(409, "That username is taken")
            raise
    u = db.one("SELECT * FROM users WHERE id=?", (user["id"],))
    return {"user": u}


@app.get("/api/me")
def me(user=Depends(auth.current_user)):
    return {"user": user,
            "venues": {v: {k: va[k] for k in ("status", "agent_address")}
                       for v in VENUES for va in [db.venue_account(user["id"], v)]}}


@app.get("/api/portfolio")
async def portfolio(user=Depends(auth.current_user)):
    states = await acc.states(user)
    cash_bal = await acc.cash(user)
    transit = cash.in_transit(user["id"])
    venue_equity = sum(s.equity for s in states.values())
    # closes made on the exchange (TP/SL, liquidation) -> history, in the background
    asyncio.create_task(_sync_outside(user, states))
    levels = tpsl.for_user(user["id"])
    positions = [{**p.to_dict(), "tpsl": tpsl.as_view(levels.get((p.venue, p.asset)))}
                 for s in states.values() for p in s.positions]
    # money one hop from a venue (e.g. USDC in the Solana wallet after a Pacifica
    # deposit stopped halfway): the user's, so it counts, and Move to cash recovers it
    parked = {}
    if settings.live:
        got = await asyncio.gather(*(acc.driver(v).parked(user) for v in states), return_exceptions=True)
        # a deposit on its way already counts as in transit: don't count it twice
        moving = {}
        for m in cash.pending_moves(user["id"]):
            if m["meta"].get("sent") and m["dst"] in states:
                moving[m["dst"]] = moving.get(m["dst"], 0.0) + m["meta"].get("receive", m["amount"] - m["fee"])
        parked = {v: round(x - moving.get(v, 0.0), 6) for v, x in zip(states, got)
                  if not isinstance(x, Exception) and x - moving.get(v, 0.0) >= 0.01}
    parked_total = sum(parked.values())
    # what Move to cash would cost / take, per row on the money screen
    exits, parked_exits = {}, {}
    if settings.live:
        keys = [(v, s.free, False) for v, s in states.items() if s.free > 1.5] + \
               [(v, x, True) for v, x in parked.items() if x >= 1]
        est = await asyncio.gather(*(rails.exit_estimate(v, a, p) for v, a, p in keys),
                                   return_exceptions=True)
        for (v, _, p), e in zip(keys, est):
            if not isinstance(e, Exception):
                (parked_exits if p else exits)[v] = e
    _snapshot(user["id"], cash_bal + transit + venue_equity + parked_total)
    return {"cash": cash_bal, "spendable": max(0.0, cash_bal - cash.reserved(user["id"])),
            "in_transit": transit, "transfers": cash.pending_moves(user["id"]),
            "equity": cash_bal + transit + venue_equity + parked_total, "venue_equity": venue_equity,
            "parked": parked, "exits": exits, "parked_exits": parked_exits,
            "upnl": sum(p["upnl"] for p in positions),
            "venues": {v: {**s.to_dict(), "name": VENUES[v].name,
                           "status": db.venue_account(user["id"], v)["status"]}
                       for v, s in states.items()},
            "positions": positions,
            "pending_jobs": [j.to_dict() for j in runner.jobs.values()
                             if j.user["id"] == user["id"] and j.status in ("running", "action_required")]}


SNAPSHOT_EVERY_S = 300
EQUITY_RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "all": None}


def _snapshot(user_id: int, equity: float) -> None:
    last = db.one("SELECT MAX(t) AS t FROM equity_snapshots WHERE user_id=?", (user_id,))
    if not last or not last["t"] or time.time() - last["t"] >= SNAPSHOT_EVERY_S:
        db.x("INSERT INTO equity_snapshots(user_id, t, equity) VALUES (?,?,?)",
             (user_id, time.time(), round(equity, 6)))


@app.get("/api/equity")
def equity_history(range: str = "24h", user=Depends(auth.current_user)):
    """Total account value over time: [[unix_s, equity], ...] oldest first."""
    if range not in EQUITY_RANGES:
        raise HTTPException(400, "range must be one of " + ", ".join(EQUITY_RANGES))
    span = EQUITY_RANGES[range]
    since = time.time() - span if span else 0
    rows = db.q("SELECT t, equity FROM equity_snapshots WHERE user_id=? AND t>=? ORDER BY t",
                (user["id"], since))
    if span is None and len(rows) > 600:          # thin long histories to ~600 points
        step = len(rows) // 600 + 1
        rows = rows[::step] + [rows[-1]]
    return {"range": range, "points": [[round(r["t"]), r["equity"]] for r in rows],
            "joined": user["created_at"]}


@app.post("/api/quote")
async def quote(req: QuoteReq, user=Depends(auth.current_user)):
    try:
        return await router.quote(acc, user, req.asset, req.side, req.margin, req.leverage,
                                  fresh=False, need_tpsl=req.tpsl)
    except ValueError as e:
        raise HTTPException(400, str(e))


_warming: dict[int, asyncio.Task] = {}


@app.post("/api/quote/warm")
async def quote_warm(req: WarmReq, user=Depends(auth.current_user)):
    """The asset screen calls this so the trade screen's first quote is instant."""
    t = _warming.get(user["id"])
    if t is None or t.done():
        _warming[user["id"]] = asyncio.create_task(router.warm(acc, user, req.asset))
    return {"ok": True}


@app.exception_handler(Paused)
async def _paused(_req: Request, e: Paused):
    return JSONResponse({"detail": str(e)}, status_code=503, headers={"Retry-After": "60"})


@app.post("/api/admin/pause")
async def admin_pause(request: Request, on: bool = True):
    """Deploy drain: only from inside the container (railway ssh) with SERVER_SECRET."""
    # uvicorn trusts X-Forwarded-For (--forwarded-allow-ips='*'), so client.host can be
    # faked from outside; anything through Railway's proxy carries that header
    host = request.client.host if request.client else ""
    if "x-forwarded-for" in request.headers or host not in ("127.0.0.1", "::1") or not hmac.compare_digest(
            request.headers.get("x-admin-secret", ""), settings.server_secret):
        raise HTTPException(404)
    maintenance.pause() if on else maintenance.resume()
    running = [{"id": j.id, "kind": j.kind, "status": j.status} for j in runner.jobs.values()
               if j.status in ("running", "action_required")]
    return {"paused": maintenance.paused(), "lapses_in_s": maintenance.remaining_s(),
            "running": running, "refill_busy": maintenance.refill_busy}


@app.post("/api/trade")
async def trade(req: TradeReq, user=Depends(auth.current_user)):
    if req.venue and req.venue not in VENUES:
        raise HTTPException(400, "unknown venue")
    return runner.submit(user, "trade", req.model_dump()).to_dict()


@app.post("/api/close")
async def close(req: CloseReq, user=Depends(auth.current_user)):
    return runner.submit(user, "close", req.model_dump()).to_dict()


@app.post("/api/tpsl")
async def set_tpsl(req: TpslReq, user=Depends(auth.current_user)):
    if req.venue not in VENUES:
        raise HTTPException(400, "unknown venue")
    return runner.submit(user, "tpsl", req.model_dump()).to_dict()


@app.post("/api/withdraw")
async def withdraw(req: WithdrawReq, user=Depends(auth.current_user)):
    return runner.submit(user, "withdraw", req.model_dump()).to_dict()


@app.get("/api/jobs/{job_id}")
def job(job_id: str, user=Depends(auth.current_user)):
    try:
        return runner.lookup(job_id, user)
    except KeyError:
        raise HTTPException(404, "job not found")


@app.post("/api/jobs/{job_id}/action")
def job_action(job_id: str, req: ActionReq, user=Depends(auth.current_user)):
    try:
        runner.get(job_id, user).resolve(req.model_dump())
    except KeyError:
        raise HTTPException(404, "job not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.get("/api/activity")
def activity(user=Depends(auth.current_user)):
    return {"moves": db.q("SELECT * FROM moves WHERE user_id=? ORDER BY id DESC LIMIT 50",
                          (user["id"],)),
            "orders": db.q("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 50",
                           (user["id"],))}


@app.get("/api/history")
def trade_history(user=Depends(auth.current_user)):
    """Closed positions (realized PnL net of fees) and every order, newest first."""
    orders = db.q("SELECT * FROM orders WHERE user_id=? ORDER BY created_at, id", (user["id"],))
    # orders saved before the leverage column: take it from the trade request
    jobs = {r["id"]: r["data"] for r in db.q(
        "SELECT id, data FROM jobs WHERE user_id=? AND kind='trade'", (user["id"],))} \
        if any(o.get("leverage") is None for o in orders) else {}
    for o in orders:
        if o.get("leverage") is None and o.get("job_id") in jobs:
            try:
                o["leverage"] = json.loads(jobs[o["job_id"]]).get("params", {}).get("leverage")
            except ValueError:
                pass
    closed, realized, lots = history.build(orders)
    return {"closed": closed[::-1], "open": lots,
            "trades": [{**o, "realized_pnl": realized.get(o["id"])} for o in orders[::-1][:300]]}


@app.post("/api/paper/faucet")
def faucet(req: FaucetReq, user=Depends(auth.current_user)):
    if settings.live:
        raise HTTPException(400, "faucet is paper-mode only")
    acc.paper.credit(user["id"], "cash", req.amount)
    db.x("INSERT INTO moves(user_id, src, dst, amount, fee, rail, status, created_at, done_at) "
         "VALUES (?,?,?,?,?,?,?,?,?)",
         (user["id"], "external", "cash", req.amount, 0, "paper_faucet", "done",
          time.time(), time.time()))
    return {"cash": acc.paper.balance(user["id"], "cash")}


# Serve the built web app (web/dist) from the same origin when present.
_dist = Path(__file__).resolve().parents[2] / "web" / "dist"
if _dist.exists():
    app.mount("/", StaticFiles(directory=_dist, html=True), name="web")


class HostRouting:
    """One server, two sites: the marketing page at / on settings.site_hosts
    (www.anyliquid.xyz), the app at / on settings.app_host (app.anyliquid.xyz).
    /api and the built files are the same on both. The build keeps the marketing
    page at /landing/, so on a site host / is rewritten to it; the old addresses
    redirect. /app/ on a site host is the app too, for old home-screen installs
    (the marketing page sends them there). Other hosts (localhost, the Railway
    domain) are left alone."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        hdr = {k: v.decode("latin-1") for k, v in scope["headers"] if k in (b"host", b"x-forwarded-host")}
        host = (hdr.get(b"x-forwarded-host") or hdr.get(b"host") or "").split(",")[0].strip().split(":")[0].lower()
        path = scope["path"]
        landing = path == "/landing" or path.startswith("/landing/")
        if host in settings.site_hosts:
            if landing:
                return await _redirect(send, "/")
            if path in ("/app", "/app/"):
                # Home-screen installs made before the app moved to its own domain are tied
                # to this one and cannot leave it without a browser bar: they get the app here.
                scope = {**scope, "path": "/index.html", "raw_path": b"/index.html"}
            elif path in ("/", "/index.html"):
                scope = {**scope, "path": "/landing/index.html", "raw_path": b"/landing/index.html"}
        elif host == settings.app_host and landing and settings.site_hosts:
            return await _redirect(send, f"https://{settings.site_hosts[0]}/")
        await self.inner(scope, receive, send)


async def _redirect(send, to: str) -> None:
    await send({"type": "http.response.start", "status": 301,
                "headers": [(b"location", to.encode()), (b"content-length", b"0")]})
    await send({"type": "http.response.body", "body": b""})


app.add_middleware(HostRouting)
