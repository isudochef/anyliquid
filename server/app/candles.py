"""Price history (OHLC candles) for the asset chart.

Hyperliquid first: its candleSnapshot API covers every HL market, HIP-3 ones
(`xyz:TSLA`) included, and serves up to 5000 candles per call. Assets HL does
not list come from the highest-volume venue that has them: ccxt venues, or
Perpl / Arcus / RISEx through their own candle APIs (sources.py fetch_ohlcv).
"""

import time

import httpx

from .config import settings
from .venues.market_data import MarketHub

INTERVAL_S = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
RANGE_S = {"1D": 86400, "1W": 7 * 86400, "1M": 30 * 86400, "3M": 90 * 86400,
           "6M": 180 * 86400, "1Y": 365 * 86400, "ALL": None}
MAX_CANDLES = 2000
PAGE_CANDLES = 1000          # older candles per scroll-back page
TTL_S = 10

_cache: dict[tuple, tuple[float, dict]] = {}
_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=10)
    return _http


async def _hyperliquid(coin: str, interval: str, start_ms: int, end_ms: int) -> list[list]:
    r = await _client().post(f"{settings.hl_api}/info", json={"type": "candleSnapshot", "req": {
        "coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}})
    r.raise_for_status()
    return [[c["t"], float(c["o"]), float(c["h"]), float(c["l"]), float(c["c"]), float(c["v"])]
            for c in r.json()]


async def get(hub: MarketHub, key: str, interval: str, rng: str, before: int | None = None) -> dict:
    if interval not in INTERVAL_S or rng.upper() not in RANGE_S:
        raise ValueError("bad interval or range")
    rng = rng.upper()
    a = hub.asset(key)
    if not a:
        raise KeyError(key)
    ck = (a.key, interval, rng, before)
    hit = _cache.get(ck)
    if hit and time.time() - hit[0] < (TTL_S if before is None else 3600):
        return hit[1]

    if before is not None:                                      # a page of older candles
        end_ms = int(before) * 1000 - 1
        span = INTERVAL_S[interval] * PAGE_CANDLES
    else:
        end_ms = int(time.time() * 1000)
        span = RANGE_S[rng] or INTERVAL_S[interval] * MAX_CANDLES
        span = min(span, INTERVAL_S[interval] * MAX_CANDLES)    # never more than MAX_CANDLES
    start_ms = end_ms - span * 1000

    order = sorted(a.markets.values(), key=lambda m: (m.venue != "hyperliquid", -m.volume_24h))
    rows, source, last_err = [], None, None
    for m in order:
        try:
            if m.venue == "hyperliquid":
                rows = await _hyperliquid(m.native, interval, start_ms, end_ms)
            else:
                ex = hub.ex[m.venue]
                if not ex.has.get("fetchOHLCV"):
                    continue
                rows = await ex.fetch_ohlcv(m.symbol, interval, since=start_ms,
                                            limit=min(MAX_CANDLES, span // INTERVAL_S[interval] + 1))
            if rows:
                source = m.venue
                break
        except Exception as e:      # try the next venue
            last_err = e
    if not rows and last_err:
        raise RuntimeError(f"no candles: {last_err}")
    out = {"asset": a.key, "interval": interval, "range": rng, "source": source,
           "candles": [[int(r[0] // 1000), r[1], r[2], r[3], r[4], r[5] or 0] for r in rows
                       if start_ms <= r[0] <= end_ms and None not in r[1:5]]}
    if len(_cache) > 500:                                       # scroll-back pages pile up
        _cache.clear()
    _cache[ck] = (time.time(), out)
    return out
