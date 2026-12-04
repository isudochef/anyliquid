"""Market data for venues ccxt doesn't cover.

MarketHub and LiveFeed were written against ccxt's Exchange interface. A venue
without ccxt support implements the subset they actually use, so the hub,
router, paper broker and live panel work for it unchanged:

    markets                     {symbol: ccxt-style market dict}, set by load_markets()
    load_markets()              symbols with base, settle, swap/active, limits
                                (leverage.max, amount.min, cost.min), precision
                                and info.name = the venue's native market id
    fetch_funding_rates()       {symbol: {fundingRate (per interval), interval
                                ("8h" / "43m"), markPrice}}
    fetch_tickers()             {symbol: {last, quoteVolume, percentage}}
    fetch_order_book(sym, n)    {bids: [[px, qty]...], asks: [...]}, best first
    watch_order_book(sym)       next book update (default: poll every BOOK_POLL_S)
    live_stats(vm)              {mark, index, oi_usd | oi_base, next_funding_ms}
    close()

Register the class in SOURCES; the venue id is its key.
"""

import asyncio
import time

BOOK_POLL_S = 1.0
TF_S = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}


def window(timeframe: str, since: int | None, limit: int | None, cap: int) -> tuple[int, int, int]:
    """(step_s, from_ms, to_ms) for a candle request: `limit` bars from `since`,
    never more than the venue's `cap` per call (the newest ones win)."""
    step = TF_S[timeframe]
    n = limit or cap
    now = int(time.time() * 1000)
    start = since if since is not None else now - n * step * 1000
    end = min(now, start + n * step * 1000)
    return step, max(start, end - cap * step * 1000), end


def weekly(rows: list[list]) -> list[list]:
    """Daily [ms, o, h, l, c, v] -> weekly bars starting Monday 00:00 UTC."""
    out: list[list] = []
    for r in rows:
        wk = (r[0] // 1000 - 345600) // 604800 * 604800 + 345600   # epoch was a Thursday
        if out and out[-1][0] == wk * 1000:
            b = out[-1]
            b[2], b[3], b[4], b[5] = max(b[2], r[2]), min(b[3], r[3]), r[4], b[5] + r[5]
        else:
            out.append([wk * 1000, *r[1:]])
    return out


class MarketSource:
    id = ""
    has = {"fetchOHLCV": False}       # candles come from another venue (candles.py)
    currencies: dict = {}

    def __init__(self, _cfg: dict | None = None):
        self.markets: dict[str, dict] = {}

    def market(self, symbol: str) -> dict:
        return self.markets[symbol]

    async def load_markets(self, reload: bool = False) -> dict:
        raise NotImplementedError

    async def fetch_funding_rates(self, symbols=None) -> dict:
        return {}

    async def fetch_tickers(self, symbols=None) -> dict:
        return {}

    async def fetch_order_book(self, symbol: str, limit: int = 50) -> dict:
        raise NotImplementedError

    async def watch_order_book(self, symbol: str, limit: int | None = None) -> dict:
        await asyncio.sleep(BOOK_POLL_S)
        return await self.fetch_order_book(symbol, 50)

    async def live_stats(self, vm) -> dict:
        return {}

    async def close(self) -> None:
        pass


def sources() -> dict[str, type[MarketSource]]:
    from .arcus_api import ArcusMarket
    from .perpl_api import PerplMarket
    from .risex_api import RisexMarket
    from .katana_api import KatanaMarket
    from .veranta_api import VerantaMarket
    return {"perpl": PerplMarket, "arcus": ArcusMarket, "risex": RisexMarket,
            "veranta": VerantaMarket, "katana": KatanaMarket}
