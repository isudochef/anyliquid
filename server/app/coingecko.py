"""Funding and basis across the whole perp market, from the CoinGecko API.

The router already knows funding on the exchanges we connect (each venue's own
API). This module adds the rest of the market, so a trader can see whether the
cheapest place to HOLD a position is one we route to, and how far each perp
trades from spot:

  derivatives tickers   GET /derivatives/exchanges/{id}?include_tickers=unexpired
                        last price, index, funding rate, open interest and 24h
                        volume of every perp on an exchange (ours and others)
  spot reference        GET /simple/price: CoinGecko's aggregated spot price
  Solana onchain spot   GET /coins/{id} (the token's Solana mint) then
                        GET /onchain/networks/solana/tokens/{mint}/pools: the price on
                        the token's busiest real Solana DEX pool (_pool_price)

What is ours and what is CoinGecko's, per row of board():
  connected exchange    price and funding from the venue's own feed (hub: exact
                        hourly rate), open interest / volume / index from CoinGecko
  other exchange        everything from CoinGecko. Its funding_rate is a percent
                        per funding period and it does not say how long the period
                        is, so PERIOD_H holds each exchange's standard period (a
                        few pairs on Binance/Bybit/OKX settle every 4h: those read
                        low by half, and the app marks these rows "approx.")

CoinGecko rounds funding_rate to 0.001%. On an 8-hour period that is about 1% a
year, fine for comparing; on an hourly period it is about 9% a year, too coarse
to rank on. So exchanges with hourly funding appear only when we connect to them
and can read the exact rate ourselves.

Rate limits: one exchange is refreshed at a time, only while somebody is looking
(REFRESH_FOR_S after the last request). Keyless calls work for derivatives and
spot at a few calls a minute; the onchain endpoints need COINGECKO_API_KEY.
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

from .config import settings
from .venues.registry import VENUES

log = logging.getLogger("coingecko")

WSOL = "So11111111111111111111111111111111111111112"

# CoinGecko derivatives exchange id -> (name, funding period in hours, chain, our venue id)
EXCHANGES: dict[str, tuple[str, float, str, str | None]] = {
    "hyperliquid":     ("Hyperliquid", 1, "Hyperliquid", "hyperliquid"),
    "lighter":         ("Lighter", 1, "Ethereum", "lighter"),
    "aster":           ("Aster", 8, "BNB Chain", "aster"),
    "pacifica":        ("Pacifica", 1, "Solana", "pacifica"),
    "arcus-futures":   ("Arcus", 1, "Arcus", "arcus"),
    "risex":           ("RISEx", 1, "RISE", "risex"),
    "binance_futures": ("Binance", 8, "Centralized", None),
    "bybit":           ("Bybit", 8, "Centralized", None),
    "okex_swap":       ("OKX", 8, "Centralized", None),
}
VENUE_TO_CG = {v: cg for cg, (_, _, _, v) in EXCHANGES.items() if v}

TICKERS_TTL_S = 180
SPOT_TTL_S = 45
SOLANA_TTL_S = 60
STALE_TICKER_S = 3600           # a perp that hasn't traded for an hour is not a price
REFRESH_FOR_S = 600

_http: httpx.AsyncClient | None = None
_tickers: dict[str, tuple[float, dict[str, dict]]] = {}      # exchange -> (fetched at, base -> ticker)
_spot: dict[str, tuple[float, dict]] = {}                    # coin id -> (fetched at, {usd, updated_at})
_mint: dict[str, str | None] = {}                            # coin id -> Solana mint (None: not on Solana)
_solana: dict[str, tuple[float, dict | None]] = {}           # mint -> (fetched at, onchain price)
_errors: dict[str, str] = {}
_last_request = 0.0
_loop_task: asyncio.Task | None = None
_gate = asyncio.Lock()
_last_call = 0.0


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        key, pro = settings.coingecko_api_key, settings.coingecko_plan == "pro"
        _http = httpx.AsyncClient(
            base_url="https://pro-api.coingecko.com/api/v3" if key and pro else "https://api.coingecko.com/api/v3",
            headers={("x-cg-pro-api-key" if pro else "x-cg-demo-api-key"): key} if key else {},
            timeout=20)
    return _http


async def _get(path: str, **params):
    """One call at a time, spaced to stay inside the plan's rate limit."""
    global _last_call
    gap = 0.3 if settings.coingecko_plan == "pro" and settings.coingecko_api_key else \
        2.5 if settings.coingecko_api_key else 13
    async with _gate:
        wait = _last_call + gap - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call = time.time()
        r = await _client().get(path, params=params)
    if r.status_code != 200:
        raise RuntimeError(f"CoinGecko {r.status_code} on {path}")
    return r.json()


def _base(t: dict) -> str:
    """'XYZ:NVDA' -> 'NVDA' (Hyperliquid's builder markets carry their dex as a prefix)."""
    return str(t.get("base") or "").split(":")[-1].upper()


def _num(x) -> float | None:
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


async def _refresh_exchange(ex: str) -> None:
    d = await _get(f"/derivatives/exchanges/{ex}", include_tickers="unexpired")
    now, best = time.time(), {}
    for t in d.get("tickers") or []:
        if t.get("contract_type") != "perpetual" or not _num(t.get("last")):
            continue
        if now - (t.get("last_traded") or 0) > STALE_TICKER_S:
            continue
        b = _base(t)
        # several perps on one coin (Aster: BTC-U, BTC-USD1): keep the one with most open interest
        if b not in best or (t.get("open_interest_usd") or 0) > (best[b].get("open_interest_usd") or 0):
            best[b] = t
    _tickers[ex] = (now, best)
    _errors.pop(ex, None)


async def _loop() -> None:
    """Keep every exchange's tickers fresh while the board is being watched."""
    while time.time() - _last_request < REFRESH_FOR_S:
        due = sorted((ex for ex in EXCHANGES if time.time() - _tickers.get(ex, (0, {}))[0] > TICKERS_TTL_S),
                     key=lambda ex: _tickers.get(ex, (0, {}))[0])
        if not due:
            await asyncio.sleep(5)
            continue
        try:
            await _refresh_exchange(due[0])
        except Exception as e:
            _errors[due[0]] = str(e)
            _tickers[due[0]] = (time.time() - TICKERS_TTL_S + 30, _tickers.get(due[0], (0, {}))[1])  # retry in 30s
            log.warning("tickers %s: %s", due[0], e)


def _watch() -> None:
    global _last_request, _loop_task
    _last_request = time.time()
    if _loop_task is None or _loop_task.done():
        _loop_task = asyncio.create_task(_loop())


async def _spot_price(coin_id: str) -> dict | None:
    hit = _spot.get(coin_id)
    if hit and time.time() - hit[0] < SPOT_TTL_S:
        return hit[1]
    try:
        d = await _get("/simple/price", ids=coin_id, vs_currencies="usd", include_last_updated_at="true")
        row = d.get(coin_id) or {}
        out = {"usd": float(row["usd"]), "updated_at": row.get("last_updated_at")} if row.get("usd") else None
    except Exception as e:
        log.warning("spot %s: %s", coin_id, e)
        return hit[1] if hit else None
    _spot[coin_id] = (time.time(), out)
    return out


USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
MIN_POOL_USD = 50_000           # a pool smaller than this is not a price reference
MIN_TURNOVER = 0.02             # 24h volume / liquidity: spoofed pools show huge liquidity and no trading


def _pool_price(mint: str, pools: list[dict]) -> dict | None:
    """The token's price on its busiest Solana pool. Only pools against USDC, USDT
    or SOL count, and only if they are really traded: wrapped SOL in particular is
    paired with fake tokens in pools that report billions of liquidity."""
    best = None
    for p in pools:
        a, r = p["attributes"], p["relationships"]
        base = r["base_token"]["data"]["id"].removeprefix("solana_")
        quote = r["quote_token"]["data"]["id"].removeprefix("solana_")
        if mint not in (base, quote):
            continue
        other = quote if base == mint else base
        if other not in (USDC, USDT, WSOL):
            continue
        liq, vol = _num(a.get("reserve_in_usd")) or 0, _num((a.get("volume_usd") or {}).get("h24")) or 0
        price = _num(a.get("base_token_price_usd" if base == mint else "quote_token_price_usd"))
        if not price or liq < MIN_POOL_USD or vol < liq * MIN_TURNOVER:
            continue
        if best is None or vol > best["volume_24h"]:
            best = {"usd": price, "mint": mint, "liquidity_usd": liq, "volume_24h": vol,
                    "pool": {"name": a.get("name"), "address": a.get("address"),
                             "dex": r["dex"]["data"]["id"], "liquidity_usd": liq}}
    return best


async def _solana_price(coin_id: str) -> dict | None:
    """The token's price on Solana DEX pools (needs an API key: onchain endpoints)."""
    if not settings.coingecko_api_key:
        return None
    try:
        if coin_id not in _mint:
            if coin_id == "solana":
                _mint[coin_id] = WSOL
            else:
                d = await _get(f"/coins/{coin_id}", localization="false", tickers="false", market_data="false",
                               community_data="false", developer_data="false", sparkline="false")
                _mint[coin_id] = (d.get("platforms") or {}).get("solana") or None
        mint = _mint[coin_id]
        if not mint:
            return None
        hit = _solana.get(mint)
        if hit and time.time() - hit[0] < SOLANA_TTL_S:
            return hit[1]
        # the token's busiest honest pool against USDC, USDT or SOL (see _pool_price)
        d = await _get(f"/onchain/networks/solana/tokens/{mint}/pools", sort="h24_volume_usd_desc")
        out = _pool_price(mint, d.get("data") or [])
        _solana[mint] = (time.time(), out)
        return out
    except Exception as e:
        log.warning("solana %s: %s", coin_id, e)
        hit = _solana.get(_mint.get(coin_id) or "")
        return hit[1] if hit else None


_pending: dict[str, asyncio.Task] = {}


def _later(key: str, fn, *args) -> None:
    """Run a refresh in the background, one at a time per key."""
    t = _pending.get(key)
    if t is None or t.done():
        _pending[key] = asyncio.create_task(fn(*args))


def _identity(found: dict[str, dict]) -> tuple[str | None, str | None]:
    """Which coin (or real-world asset) this ticker symbol is: the id most exchanges
    agree on, so another coin that happens to share the symbol is left out."""
    votes: dict[tuple, int] = {}
    for t in found.values():
        k = (t.get("coin_id"), t.get("rwa_id"))
        if k != (None, None):
            votes[k] = votes.get(k, 0) + 1
    return max(votes, key=votes.get) if votes else (None, None)


async def board(hub, asset: str) -> dict | None:
    """Funding, premium to index and open interest for `asset` on every exchange."""
    a = hub.asset(asset)
    if not a:
        return None
    _watch()
    found = {ex: tk[a.key.upper()] for ex, (_, tk) in _tickers.items() if a.key.upper() in tk}
    coin_id, rwa_id = _identity(found)
    found = {ex: t for ex, t in found.items()
             if (t.get("coin_id"), t.get("rwa_id")) in ((coin_id, rwa_id), (None, None))}
    rows = []

    def facts(t: dict | None) -> dict:
        last, index = _num((t or {}).get("last")), _num((t or {}).get("index"))
        return {"index": index,
                "premium_pct": (last - index) / index * 100 if last and index else None,
                "oi_usd": _num((t or {}).get("open_interest_usd")),
                "volume_usd": _num(((t or {}).get("converted_volume") or {}).get("usd")),
                "trade_url": (t or {}).get("trade_url")}

    for v, vm in a.markets.items():                      # exchanges we route to: exact numbers from their feeds
        if v not in VENUES or not VENUES[v].live or not vm.mark:
            continue
        cg = VENUE_TO_CG.get(v)
        rows.append({"id": cg or v, "name": VENUES[v].name, "venue": v, "chain": VENUES[v].chain,
                     "price": vm.mark, "funding_h": vm.funding_h, "period_h": None, "funding_source": "exchange",
                     **facts(found.get(cg) if cg else None)})
    for ex, (name, period_h, chain, venue) in EXCHANGES.items():
        t = found.get(ex)
        if venue or not t:
            continue
        rate = _num(t.get("funding_rate"))
        rows.append({"id": ex, "name": name, "venue": None, "chain": chain, "price": _num(t.get("last")),
                     "funding_h": rate / 100 / period_h if rate is not None else None, "period_h": period_h,
                     "funding_source": "coingecko", **facts(t)})

    spot = solana = None
    if coin_id:                       # served from cache; refreshed behind the request (calls are rate-spaced)
        _later(f"spot:{coin_id}", _spot_price, coin_id)
        _later(f"solana:{coin_id}", _solana_price, coin_id)
        spot = (_spot.get(coin_id) or (0, None))[1]
        solana = (_solana.get(_mint.get(coin_id) or "") or (0, None))[1]
    if solana and spot:
        solana = {**solana, "vs_spot_pct": (solana["usd"] - spot["usd"]) / spot["usd"] * 100}
    loaded = [ex for ex in EXCHANGES if ex in _tickers]
    return {"asset": a.key, "at": time.time(), "coin_id": coin_id, "rwa_id": rwa_id,
            "spot": spot, "solana": solana, "rows": rows,
            "onchain": bool(settings.coingecko_api_key),
            "loading": len(loaded) < len(EXCHANGES) or bool(coin_id and coin_id not in _spot), "exchanges_loaded": len(loaded),
            "exchanges_total": len(EXCHANGES),
            "tickers_at": min((_tickers[ex][0] for ex in loaded), default=None)}
