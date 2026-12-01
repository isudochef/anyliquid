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

BOOK_POLL_S = 1.0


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
    return {"perpl": PerplMarket, "arcus": ArcusMarket, "risex": RisexMarket}
