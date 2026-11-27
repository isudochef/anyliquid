"""Real-time market view for one asset across every venue that lists it.

Order books stream over each venue's WebSocket (ccxt.pro watch_order_book).
The rest of the "is this venue healthy right now" data comes from whichever
source each venue offers, polled every few seconds:

    venue        book   mark / index / OI / next funding
    hyperliquid  REST   REST metaAndAssetCtxs. Book: REST l2Book every 0.5 s,
                 0.5s   because its l2Book WS pushed only every 2-12 s (measured
                        2026-11-18) while REST changed on every poll. ccxt's WS
                        ticker is broken (subscribes webData2 for a zero address).
    lighter      WS     WS ticker (mark, index, funding_timestamp; open_interest
                        is already USD, one side; open_interest_usd counts both)
    pacifica     WS     REST /info/prices (mark, oracle, open_interest)
    aster        WS     REST premiumIndex + openInterest

Funding rate itself comes from the MarketHub (same normalised hourly rate the
router uses), so the panel and the routing never disagree.

Subscriptions are reference counted per asset: the first viewer starts the
watchers, they stop STOP_AFTER_S after the last viewer leaves.
"""

import asyncio
import logging
import math
import time

import ccxt.pro as pro
import httpx

from .sources import MarketSource

log = logging.getLogger("live")

LEVELS = 12
STATS_EVERY_S = 3
STOP_AFTER_S = 30
HL_BOOK_EVERY_S = 0.5
_HL_INFO = "https://api.hyperliquid.xyz/info"
_PAC_PRICES = "https://api.pacifica.fi/api/v1/info/prices"
_ASTER = "https://fapi.asterdex.com/fapi/v1"


def _f(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def summarize_book(bids: list, asks: list, levels: int = LEVELS) -> dict | None:
    """Top levels plus spread and the depth within 1% of mid on each side."""
    if not bids or not asks:
        return None
    bb, ba = float(bids[0][0]), float(asks[0][0])
    mid = (bb + ba) / 2
    lo, hi = mid * 0.99, mid * 1.01
    return {
        "bids": [[float(p), float(s)] for p, s, *_ in bids[:levels]],
        "asks": [[float(p), float(s)] for p, s, *_ in asks[:levels]],
        "mid": mid,
        "spread_bps": (ba - bb) / mid * 1e4,
        "depth_bid_1pct": sum(float(p) * float(s) for p, s, *_ in bids if float(p) >= lo),
        "depth_ask_1pct": sum(float(p) * float(s) for p, s, *_ in asks if float(p) <= hi),
    }


def _next_hour_ms() -> int:
    return (int(time.time()) // 3600 + 1) * 3600 * 1000


class _Shared:
    """Venue-wide REST snapshots, shared by every subscribed asset."""

    def __init__(self):
        self._cache: dict[str, tuple[float, object]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, key: str, fetch, ttl: float = 2.0):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            val = await fetch()
            self._cache[key] = (time.time(), val)
            return val


class Sub:
    def __init__(self, asset: str):
        self.asset = asset
        self.viewers = 0
        self.tasks: list[asyncio.Task] = []
        self.data: dict[str, dict] = {}
        self.idle_since: float | None = None
        self.version = 0

    def put(self, venue: str, **kw) -> None:
        self.data.setdefault(venue, {}).update(kw)
        self.version += 1


class LiveFeed:
    def __init__(self, hub):
        self.hub = hub
        self.ws: dict[str, pro.Exchange] = {}
        self.subs: dict[str, Sub] = {}
        self.shared = _Shared()
        self.http = httpx.AsyncClient(timeout=10)
        self._reaper: asyncio.Task | None = None

    # ---- lifecycle -------------------------------------------------------
    def _client(self, venue: str) -> pro.Exchange:
        if isinstance(self.hub.ex.get(venue), MarketSource):
            return self.hub.ex[venue]           # same object streams (or polls) its books
        ex = self.ws.get(venue)
        if ex is None:
            ex = getattr(pro, venue)({"enableRateLimit": True})
            src = self.hub.ex.get(venue)
            if src is not None and src.markets:
                ex.set_markets(src.markets, src.currencies)   # skip a second load_markets
            self.ws[venue] = ex
        return ex

    async def subscribe(self, asset: str, venue: str | None = None) -> Sub:
        a = self.hub.asset(asset)
        if not a or (venue and venue not in a.markets):
            raise KeyError(asset)
        key = f"{a.key}|{venue or '*'}"
        sub = self.subs.get(key)
        if sub is None:
            sub = self.subs[key] = Sub(a.key)
            wanted = [(venue, a.markets[venue])] if venue else list(a.markets.items())
            for venue, vm in wanted:
                sub.put(venue, id=venue, symbol=vm.symbol, book=None, stats=None,
                        book_ts=None, stats_ts=None, error=None)
                sub.tasks.append(asyncio.create_task(self._watch_book(sub, venue, vm)))
                sub.tasks.append(asyncio.create_task(self._watch_stats(sub, venue, vm)))
        sub.viewers += 1
        sub.idle_since = None
        if self._reaper is None:
            self._reaper = asyncio.create_task(self._reap())
        return sub

    def unsubscribe(self, sub: Sub) -> None:
        sub.viewers = max(0, sub.viewers - 1)
        if sub.viewers == 0:
            sub.idle_since = time.time()

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(5)
            for key, sub in list(self.subs.items()):
                if sub.viewers == 0 and sub.idle_since and time.time() - sub.idle_since > STOP_AFTER_S:
                    for t in sub.tasks:
                        t.cancel()
                    del self.subs[key]

    async def close(self) -> None:
        for sub in self.subs.values():
            for t in sub.tasks:
                t.cancel()
        if self._reaper:
            self._reaper.cancel()
        await asyncio.gather(*[e.close() for e in self.ws.values()
                               if not isinstance(e, MarketSource)], return_exceptions=True)
        await self.http.aclose()

    # ---- order books -----------------------------------------------------
    async def _hl_book(self, vm) -> dict:
        await asyncio.sleep(HL_BOOK_EVERY_S)
        d = (await self.http.post(_HL_INFO, json={"type": "l2Book", "coin": vm.native})).json()
        bids, asks = d["levels"]
        return {"bids": [[float(x["px"]), float(x["sz"])] for x in bids],
                "asks": [[float(x["px"]), float(x["sz"])] for x in asks]}

    async def _watch_book(self, sub: Sub, venue: str, vm) -> None:
        backoff = 1
        while True:
            try:
                if venue == "hyperliquid":
                    ob = await self._hl_book(vm)
                else:
                    ob = await self._client(venue).watch_order_book(vm.symbol)
                book = summarize_book(ob.get("bids") or [], ob.get("asks") or [])
                if book:
                    sub.put(venue, book=book, book_ts=time.time(), error=None)
                backoff = 1
            except asyncio.CancelledError:
                raise
            except Exception as e:
                sub.put(venue, error=f"book: {type(e).__name__}")
                log.info("%s %s book: %s", venue, vm.symbol, str(e)[:160])
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    # ---- mark / index / open interest / next funding -----------------------
    async def _watch_stats(self, sub: Sub, venue: str, vm) -> None:
        fn = {"hyperliquid": self._hl, "lighter": self._lighter,
              "pacifica": self._pacifica, "aster": self._aster}.get(venue)
        if fn is None and isinstance(self.hub.ex.get(venue), MarketSource):
            fn = self.hub.ex[venue].live_stats
        if fn is None:
            return
        while True:
            try:
                raw = await fn(vm)
                mark = raw.get("mark") or vm.mark
                oi = raw.get("oi_base")
                oi_usd = raw.get("oi_usd")
                sub.put(venue, stats_ts=time.time(), stats={
                    "mark": mark,
                    "index": raw.get("index"),
                    "open_interest_usd": oi_usd if oi_usd is not None
                    else (oi * mark if oi is not None and mark else None),
                    "next_funding_ms": raw.get("next_funding_ms"),
                    "funding_h": vm.funding_h,
                    "volume_24h": vm.volume_24h,
                    "change_24h": vm.change_24h,
                    "max_leverage": vm.max_leverage,
                })
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info("%s %s stats: %s", venue, vm.symbol, str(e)[:160])
            if venue != "lighter":          # lighter's source is a WS stream: no sleep
                await asyncio.sleep(STATS_EVERY_S)

    async def _hl(self, vm) -> dict:
        dex = vm.native.split(":")[0] if ":" in vm.native else ""

        async def fetch():
            body = {"type": "metaAndAssetCtxs", **({"dex": dex} if dex else {})}
            meta, ctxs = (await self.http.post(_HL_INFO, json=body)).json()
            return {u["name"]: c for u, c in zip(meta["universe"], ctxs)}
        ctx = (await self.shared.get(f"hl:{dex}", fetch)).get(vm.native) or {}
        return {"mark": _f(ctx.get("markPx")), "index": _f(ctx.get("oraclePx")),
                "oi_base": _f(ctx.get("openInterest")), "next_funding_ms": _next_hour_ms()}

    async def _pacifica(self, vm) -> dict:
        async def fetch():
            rows = (await self.http.get(_PAC_PRICES)).json().get("data") or []
            return {r["symbol"]: r for r in rows}
        r = (await self.shared.get("pac", fetch)).get(vm.native) or {}
        return {"mark": _f(r.get("mark")), "index": _f(r.get("oracle")),
                "oi_base": _f(r.get("open_interest")), "next_funding_ms": _next_hour_ms()}

    async def _aster(self, vm) -> dict:
        sym = self._client("aster").market(vm.symbol)["id"]
        pi, oi = await asyncio.gather(
            self.http.get(f"{_ASTER}/premiumIndex", params={"symbol": sym}),
            self.http.get(f"{_ASTER}/openInterest", params={"symbol": sym}))
        pi, oi = pi.json(), oi.json()
        return {"mark": _f(pi.get("markPrice")), "index": _f(pi.get("indexPrice")),
                "oi_base": _f(oi.get("openInterest")),
                "next_funding_ms": int(pi["nextFundingTime"]) if pi.get("nextFundingTime") else None}

    async def _lighter(self, vm) -> dict:
        t = await self._client("lighter").watch_ticker(vm.symbol)
        info = t.get("info") or {}
        ts = _f(info.get("funding_timestamp"))
        nxt = None
        if ts:
            ts_ms = ts if ts > 1e12 else ts * 1000
            nxt = int(ts_ms) if ts_ms > time.time() * 1000 else _next_hour_ms()
        return {"mark": _f(info.get("mark_price")) or _f(t.get("markPrice")),
                "index": _f(info.get("index_price")) or _f(t.get("indexPrice")),
                "oi_usd": _f(info.get("open_interest")), "next_funding_ms": nxt or _next_hour_ms()}

    # ---- snapshot for clients ------------------------------------------------
    def snapshot(self, sub: Sub) -> dict:
        now = time.time()
        venues = []
        for venue, d in sub.data.items():
            venues.append({**d, "venue": venue, "book_age_ms": int((now - d["book_ts"]) * 1000) if d.get("book_ts") else None,
                           "stats_age_ms": int((now - d["stats_ts"]) * 1000) if d.get("stats_ts") else None})
        live = [v for v in venues if v.get("book")]
        best_bid = max(live, key=lambda v: v["book"]["bids"][0][0], default=None)
        best_ask = min(live, key=lambda v: v["book"]["asks"][0][0], default=None)
        return {
            "asset": sub.asset, "ts": now, "venues": venues,
            "best_bid": {"venue": best_bid["venue"], "price": best_bid["book"]["bids"][0][0]} if best_bid else None,
            "best_ask": {"venue": best_ask["venue"], "price": best_ask["book"]["asks"][0][0]} if best_ask else None,
        }
