"""Unified market data across venues, via public (keyless) ccxt clients.

Same approach as the funding-rate-arbitrage scanner: ccxt for every venue's
markets / funding / order books, with the scanner's interval fallbacks for
venues whose ccxt funding response carries no interval.

The hub folds each venue's market for an asset into one row keyed by a
canonical name, so the UI can show "BTC" once with every venue behind it.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field

import ccxt.async_support as ccxt

from .registry import VENUES
from .sources import sources

log = logging.getLogger("markets")
REFRESH_S = 15
BOOK_TTL_S = 1.5
# Aster lists USDT, USD1, USDC and U perps; we fund it with USDC that counts as
# collateral for USDT perps in multi-asset mode, so only USDT-settled markets.
SETTLE_OK = {"hyperliquid": {"USDC"}, "lighter": {"USDC"}, "pacifica": {"USDC"},
             "aster": {"USDT"}, "perpl": {"AUSD"},
             "arcus": {"USDG"}, "risex": {"USDC"}, "veranta": {"USDC"}, "katana": {"USDC"}}


@dataclass
class VenueMarket:
    venue: str
    symbol: str            # ccxt unified symbol on that venue
    native: str            # venue-native name/id (e.g. 'xyz:TSLA', market_id)
    mark: float | None = None
    funding_h: float | None = None   # hourly funding rate (fraction), + = longs pay
    max_leverage: float = 10
    min_notional: float = 0
    min_qty: float = 0     # smallest order in coins (limit or lot step, whichever is larger)
    qty_step: float = 0    # lot step: order sizes are rounded down to a multiple of this
    volume_24h: float = 0
    change_24h: float | None = None  # percent
    hip3: bool = False


@dataclass
class Asset:
    key: str
    category: str = "crypto"
    markets: dict = field(default_factory=dict)  # venue -> VenueMarket


def _lev(m: dict, venue: str) -> float:
    lev = ((m.get("limits") or {}).get("leverage") or {}).get("max")
    if lev:
        return float(lev)
    info = m.get("info") or {}
    if venue == "lighter" and info.get("min_initial_margin_fraction"):
        return 10000 / float(info["min_initial_margin_fraction"])
    for k in ("max_leverage", "maxLeverage"):
        if info.get(k):
            return float(info[k])
    return 10.0


def _interval_h(fr: dict, venue: str) -> float:
    iv = (fr.get("interval") or "").strip().lower()
    try:
        if iv.endswith("h"):
            return float(iv[:-1])
        if iv.endswith("m"):
            return float(iv[:-1]) / 60
    except ValueError:
        pass
    return VENUES[venue].funding_interval_h


class MarketHub:
    def __init__(self, venues: list[str]):
        self.venues = venues
        self.ex: dict[str, ccxt.Exchange] = {}
        self.assets: dict[str, Asset] = {}
        self.by_symbol: dict[tuple, str] = {}      # (venue, symbol) -> asset key
        self.updated_at = 0.0
        self.ready = asyncio.Event()
        self._books: dict[tuple, tuple] = {}
        self._task = None
        # Hyperliquid HIP-3 dex -> collateral token index (0 = USDC). We fund
        # Hyperliquid with USDC only, so other-collateral dexes are not listed.
        self.hl_dex_collateral: dict[str, int] = {}

    async def start(self) -> None:
        custom = sources()            # venues ccxt doesn't cover (sources.py)
        for v in self.venues:
            self.ex[v] = custom[v]() if v in custom else \
                getattr(ccxt, v)({"enableRateLimit": True, "options": {"defaultType": "swap"}})
        results = await asyncio.gather(*[e.load_markets() for e in self.ex.values()],
                                       return_exceptions=True)
        for v, r in zip(list(self.ex), results):
            if isinstance(r, Exception):
                log.error("load_markets %s failed: %s", v, r)
        if "hyperliquid" in self.ex:
            await self._load_hl_dexes()
        self._build_catalog()
        await self.refresh()
        self.ready.set()
        self._task = asyncio.create_task(self._loop())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
        await asyncio.gather(*[e.close() for e in self.ex.values()], return_exceptions=True)

    async def _load_hl_dexes(self) -> None:
        ex = self.ex["hyperliquid"]
        try:
            dexes = [d["name"] for d in await ex.publicPostInfo({"type": "perpDexs"}) if d]
            metas = await asyncio.gather(*[ex.publicPostInfo({"type": "meta", "dex": d}) for d in dexes],
                                         return_exceptions=True)
            self.hl_dex_collateral = {d: int(m.get("collateralToken") or 0)
                                      for d, m in zip(dexes, metas) if isinstance(m, dict)}
            log.info("hyperliquid dexes: %s", self.hl_dex_collateral)
        except Exception as e:
            log.warning("hyperliquid dex list failed: %s", e)

    def hl_usdc_dexes(self) -> list[str]:
        return [d for d, c in self.hl_dex_collateral.items() if c == 0]

    # ---- catalog --------------------------------------------------------
    def _swaps(self, v: str) -> list[dict]:
        ex = self.ex[v]
        if not ex.markets:
            return []
        return [m for m in ex.markets.values()
                if m.get("swap") and m.get("active") is not False
                and m.get("settle") in SETTLE_OK[v]]

    def _build_catalog(self) -> None:
        all_bases = {m["base"] for v in self.ex for m in self._swaps(v)}
        assets: dict[str, Asset] = {}
        for v in self.ex:
            for m in self._swaps(v):
                info = m.get("info") or {}
                base, hip3 = m["base"], bool(info.get("dex"))
                if hip3:                      # 'XYZ-TSLA' -> 'TSLA'
                    base = base.split("-", 1)[1]
                    if self.hl_dex_collateral.get(str(info.get("dex")), 0) != 0:
                        continue              # USDH / USDe / USDT collateral: we can't fund it
                if base.startswith("K") and "1000" + base[1:] in all_bases:
                    base = "1000" + base[1:]  # Hyperliquid/Pacifica kPEPE == 1000PEPE
                vol = float(info.get("dayNtlVlm") or 0)
                vm = VenueMarket(
                    venue=v, symbol=m["symbol"],
                    native=str(info.get("name") or m["id"]),
                    max_leverage=_lev(m, v),
                    min_notional=max(float(((m.get("limits") or {}).get("cost") or {}).get("min") or 0),
                                     # $10 minimum order value on HL and Pacifica (ccxt reports none
                                     # for Pacifica: order rejected 2026-12-08, "9.4280 < 10")
                                     10.0 if v in ("hyperliquid", "pacifica") else 0.0),
                    min_qty=max(float(((m.get("limits") or {}).get("amount") or {}).get("min") or 0),
                                float((m.get("precision") or {}).get("amount") or 0)),
                    qty_step=float((m.get("precision") or {}).get("amount") or 0),
                    volume_24h=vol, hip3=hip3)
                a = assets.setdefault(base, Asset(base))
                if hip3 or info.get("tradfi"):     # HIP-3 dexes, Arcus equities/ETFs
                    a.category = "tradfi"
                cur = a.markets.get(v)
                # several HIP-3 dexes can list the same stock: keep the liquid one
                if cur is None or vm.volume_24h > cur.volume_24h:
                    a.markets[v] = vm
        self.assets = assets
        self.by_symbol = {(vm.venue, vm.symbol): a.key
                          for a in assets.values() for vm in a.markets.values()}
        log.info("catalog: %d assets across %s", len(assets), list(self.ex))

    # ---- live fields ----------------------------------------------------
    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(REFRESH_S)
            try:
                await self.refresh()
            except Exception as e:  # never let the refresher die
                log.warning("refresh failed: %s", e)

    async def _refresh_venue(self, v: str) -> None:
        ex = self.ex[v]
        if not ex.markets:
            return
        fr = await ex.fetch_funding_rates()
        tickers = {}
        if v != "hyperliquid":   # HL tickers take ~12s; its funding rows carry mark + ctx
            try:
                tickers = await ex.fetch_tickers()
            except Exception as e:
                log.debug("tickers %s: %s", v, e)
        for (venue, sym), key in self.by_symbol.items():
            if venue != v:
                continue
            vm = self.assets[key].markets[v]
            f, t = fr.get(sym) or {}, tickers.get(sym) or {}
            rate = f.get("fundingRate")
            if rate is not None:
                vm.funding_h = float(rate) / _interval_h(f, v)
            mark = f.get("markPrice") or t.get("last") or t.get("close")
            if mark:
                vm.mark = float(mark)
            info = f.get("info") or {}
            if v == "hyperliquid" and isinstance(info, dict):
                if info.get("dayNtlVlm"):
                    vm.volume_24h = float(info["dayNtlVlm"])
                if info.get("prevDayPx") and vm.mark:
                    vm.change_24h = (vm.mark / float(info["prevDayPx"]) - 1) * 100
            if t.get("quoteVolume"):
                vm.volume_24h = float(t["quoteVolume"])
            if t.get("percentage") is not None:
                vm.change_24h = float(t["percentage"])
        if v == "hyperliquid":
            await self._refresh_hip3(ex)

    async def _refresh_hip3(self, ex) -> None:
        """ccxt's fetch_funding_rates skips builder-deployed (HIP-3) perps, so
        read their contexts natively, one metaAndAssetCtxs call per dex."""
        hip3 = {vm.native: vm for a in self.assets.values()
                for vm in a.markets.values() if vm.venue == "hyperliquid" and vm.hip3}
        dexes = {n.split(":")[0] for n in hip3}
        res = await asyncio.gather(*[ex.publicPostInfo({"type": "metaAndAssetCtxs", "dex": d})
                                     for d in dexes], return_exceptions=True)
        for r in res:
            if isinstance(r, Exception) or not isinstance(r, list) or len(r) < 2:
                continue
            for u, ctx in zip(r[0].get("universe", []), r[1]):
                vm = hip3.get(u.get("name"))
                if not vm or not ctx.get("markPx"):
                    continue
                vm.mark = float(ctx["markPx"])
                vm.funding_h = float(ctx.get("funding") or 0)   # HL funding is hourly
                vm.volume_24h = float(ctx.get("dayNtlVlm") or 0)
                if ctx.get("prevDayPx"):
                    vm.change_24h = (vm.mark / float(ctx["prevDayPx"]) - 1) * 100

    async def refresh(self) -> None:
        res = await asyncio.gather(*[self._refresh_venue(v) for v in self.ex],
                                   return_exceptions=True)
        for v, r in zip(list(self.ex), res):
            if isinstance(r, Exception):
                log.warning("refresh %s: %s: %s", v, type(r).__name__, r)
        self.updated_at = time.time()

    # ---- queries --------------------------------------------------------
    def asset(self, key: str) -> Asset | None:
        return self.assets.get(key)

    def market(self, key: str, venue: str) -> VenueMarket | None:
        a = self.assets.get(key)
        return a.markets.get(venue) if a else None

    def mark(self, key: str, venue: str) -> float | None:
        m = self.market(key, venue)
        return m.mark if m else None

    async def book(self, venue: str, symbol: str, limit: int = 50,
                   max_age: float | None = None) -> dict:
        k = (venue, symbol)
        hit = self._books.get(k)
        if hit and time.time() - hit[0] < (BOOK_TTL_S if max_age is None else max_age):
            return hit[1]
        ob = await self.ex[venue].fetch_order_book(symbol, limit=limit)
        # Some venues return unsorted levels; walking requires best-first.
        ob["bids"] = sorted(ob.get("bids") or [], key=lambda l: -l[0])
        ob["asks"] = sorted(ob.get("asks") or [], key=lambda l: l[0])
        self._books[k] = (time.time(), ob)
        return ob

    def listing(self) -> list[dict]:
        rows = []
        for a in self.assets.values():
            ms = [m for m in a.markets.values() if m.mark]
            if not ms:
                continue
            ref = max(ms, key=lambda m: m.volume_24h)
            rows.append({
                "asset": a.key, "category": a.category,
                "price": ref.mark, "change_24h": ref.change_24h,
                "volume_24h": sum(m.volume_24h for m in ms),
                "max_leverage": max(m.max_leverage for m in ms),
                "venues": [{"venue": m.venue, "symbol": m.symbol, "mark": m.mark,
                            "funding_h": m.funding_h, "max_leverage": m.max_leverage, "hip3": m.hip3}
                           for m in sorted(ms, key=lambda m: m.venue)],
            })
        rows.sort(key=lambda r: -r["volume_24h"])
        return rows


def walk_book(levels: list, qty: float) -> tuple[float | None, float]:
    """VWAP for taking `qty` base from best-first levels -> (avg_px, filled_qty).
    Same walk the scanner's executable_prices / PaperExecutor use."""
    rem, cost = qty, 0.0
    for lvl in levels:
        px, q = float(lvl[0]), float(lvl[1])
        take = min(q, rem)
        cost += take * px
        rem -= take
        if rem <= 1e-15:
            break
    filled = qty - max(rem, 0)
    return ((cost / filled) if filled > 0 else None), filled
