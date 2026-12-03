"""Veranta (formerly Avantis) venue facts, market data and intent signing.

Docs: https://sdk.veranta.xyz (llms-full.txt), tx-builder OpenAPI at
https://tx-builder.veranta.xyz/openapi.json. Verified against mainnet
2026-12-03:

  chain        Base (8453), collateral native USDC (6 dp). Oracle-priced pool
               (Pyth / Lazer feeds), no order book: a fill is the feed price
               plus the pair's spread (and a dynamic spread for size/skew).
  markets      data.veranta.xyz/v2/trading -> pairInfos: crypto, forex,
               commodities, equities. Fees per pair (crypto 0.045% open and
               close), minimum position (minLevPosUSDC, $100 on crypto).
               "_UPSIDE" pairs (profit share instead of fees) are left out.
  prices       feed-v3 /v1/stream (SSE, Lazer feed ids): every pair in seconds.
  account      none. Collateral is pulled per trade from the trader's own Base
               wallet (one-time USDC approval to TradingStorage) and paid back
               there on close, so the venue "balance" is that wallet's USDC.
  delegate     an API key the wallet authorises once (setDelegate on the
               TradingRouter): it signs trade intents, it can never move funds.
  orders       the trader or a delegate signs an EIP-712 intent built by the
               tx-builder; the batched-market service prices, executes and
               streams the outcome (gasless). Market orders only.
"""

import json
import random
import time

import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

from ..config import settings
from .sources import MarketSource, TF_S

CHAIN_ID = 8453
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"            # native USDC on Base
TRADING_ROUTER = "0x44914408af82bC9983bbb330e3578E1105e11d4e"   # Avantis Trading (proxy)
TRADING_STORAGE = "0x8a311D7048c35985aa31C131B9A13e03a5f7422d"  # pulls collateral
SET_DELEGATE_SEL = "0x" + keccak(text="setDelegate(address,uint256)")[:4].hex()   # 0xd6a510d9
DELEGATE_DAYS = 90
P10 = 10 ** 10                                                   # prices / leverage scale
MARKET_OPEN, MARKET_CLOSE = 0, 1                                 # batched-market orderType
TERMINAL = {"MarketOrderExecuted", "MarketOrderCanceled", "Error", "PositionSizeIncreased"}
UA = {"User-Agent": "Mozilla/5.0 (anyliquid)"}
_EIP712_DOMAIN = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                  {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}]
_INT_TYPES = {"uint256", "int256", "uint8", "uint192", "uint64", "uint32", "uint16", "uint128"}


class VerantaError(RuntimeError):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def safe_nonce() -> int:
    """A random intent nonce that stays exact in JavaScript (< 2**53): intents
    the browser signs go through JSON numbers."""
    return random.randrange(1, 2 ** 52)


# ---- tx-builder -----------------------------------------------------------
async def txb(http: httpx.AsyncClient, path: str, **params) -> dict:
    r = await http.get(f"{settings.veranta_txb}{path}",
                       params={k: v for k, v in params.items() if v is not None}, headers=UA)
    try:
        d = r.json()
    except ValueError:
        raise VerantaError(f"Veranta {path}: HTTP {r.status_code}")
    if r.status_code >= 400 or not d.get("ok", True):
        err = d.get("error") or d.get("message") or d
        raise VerantaError(f"Veranta {path}: {str(err)[:300]}")
    return d.get("data", d)


def int_message(types: dict, primary: str, message: dict) -> dict:
    """The API's decimal strings -> ints, driven by the EIP-712 types."""
    fields = {f["name"]: f["type"] for f in types[primary]}
    out = {}
    for k, v in message.items():
        t = fields.get(k)
        if t in _INT_TYPES:
            out[k] = int(v)
        elif t in types:
            out[k] = int_message(types, t, v)
        else:
            out[k] = v
    return out


def typed(intent: dict) -> dict:
    """Intent payload -> viem-shaped typed data (ints, no EIP712Domain)."""
    types = {k: v for k, v in intent["types"].items() if k != "EIP712Domain"}
    return {"domain": intent["domain"], "types": types, "primaryType": intent["primaryType"],
            "message": int_message(types, intent["primaryType"], intent["message"])}


def digest_ok(intent: dict) -> bool:
    """Our own EIP-712 hash of the intent equals the one Veranta reports."""
    td = typed(intent)
    full = {**td, "types": {"EIP712Domain": _EIP712_DOMAIN, **td["types"]}}
    msg = encode_typed_data(full_message=full)
    h = keccak(b"\x19" + msg.version + msg.header + msg.body)
    return "0x" + h.hex() == str(intent.get("digest", "")).lower()


def recover(intent: dict, sig: str) -> str:
    td = typed(intent)
    full = {**td, "types": {"EIP712Domain": _EIP712_DOMAIN, **td["types"]}}
    return Account.recover_message(encode_typed_data(full_message=full), signature=sig)


class Delegate:
    """The trading key a wallet authorised (secp256k1)."""

    def __init__(self, key_hex: str):
        self.acct = Account.from_key(key_hex)

    @staticmethod
    def new() -> tuple["Delegate", str]:
        a = Account.create()
        return Delegate(a.key.hex()), a.key.hex()

    @property
    def address(self) -> str:
        return self.acct.address

    def sign(self, intent: dict) -> str:
        if not digest_ok(intent):
            raise VerantaError("Veranta's order doesn't match its own hash; not signing")
        td = typed(intent)
        full = {**td, "types": {"EIP712Domain": _EIP712_DOMAIN, **td["types"]}}
        return "0x" + self.acct.sign_message(encode_typed_data(full_message=full)).signature.hex().removeprefix("0x")


def check_domain(intent: dict) -> None:
    d = intent.get("domain") or {}
    if int(d.get("chainId") or 0) != CHAIN_ID or \
            str(d.get("verifyingContract", "")).lower() != TRADING_ROUTER.lower():
        raise VerantaError("Veranta asked to sign for an unexpected contract; refused")


# ---- onboarding transactions (built here, not taken from the API) ----------
def set_delegate_tx(delegate: str, expiry_s: int) -> dict:
    data = SET_DELEGATE_SEL + delegate.lower().removeprefix("0x").rjust(64, "0") + hex(expiry_s)[2:].rjust(64, "0")
    return {"chainId": CHAIN_ID, "to": TRADING_ROUTER, "data": data, "value": "0",
            "label": "Allow trading on Veranta (cannot withdraw)"}


def approve_tx() -> dict:
    data = ("0x095ea7b3" + TRADING_STORAGE.lower().removeprefix("0x").rjust(64, "0") + "f" * 64)
    return {"chainId": CHAIN_ID, "to": USDC, "data": data, "value": "0",
            "label": "Let Veranta use your Base USDC as trade collateral"}


# ---- batched-market execution --------------------------------------------
async def execute(http: httpx.AsyncClient, order_type: int, intent: dict, signature: str,
                  timeout_s: float = 90) -> dict:
    """Submit a signed market intent; returns the terminal MarketOrderExecuted
    payload. Raises VerantaError on a cancel / error."""
    body = {"orderType": order_type, "erc712": {"userIntent": intent["encodedIntent"],
                                               "userSignature": signature}}
    url = f"{settings.veranta_api}/batched-market"
    tracking, last_seq = None, None
    try:
        async with http.stream("POST", f"{url}/market/execute-batched", json=body, headers=UA,
                               timeout=httpx.Timeout(20, read=75)) as r:
            if r.status_code >= 400:
                raise VerantaError(f"Veranta refused the order: {(await r.aread()).decode()[:300]}")
            ev, data, seq = None, [], None
            async for line in r.aiter_lines():
                line = line.rstrip("\r")
                if line == "":
                    if ev:
                        payload = json.loads("\n".join(data) or "{}")
                        if ev == "MarketOrderAccepted":
                            tracking = payload.get("trackingId") or tracking
                        elif ev in TERMINAL:
                            if ev == "Error" and payload.get("code") == "STREAM_TIMEOUT":
                                break
                            return _settle(ev, payload)
                        last_seq = seq if seq is not None else last_seq
                    ev, data, seq = None, [], None
                elif line.startswith(":"):
                    continue
                else:
                    f, _, v = line.partition(":")
                    v = v.removeprefix(" ")
                    if f == "event":
                        ev = v
                    elif f == "data":
                        data.append(v)
                    elif f == "id":
                        seq = int(v) if v.isdigit() else None
    except httpx.HTTPError:
        if not tracking:
            raise VerantaError("couldn't reach Veranta's order service; nothing was sent")
    if not tracking:
        raise VerantaError("Veranta's order service ended without accepting the order")
    deadline = time.time() + timeout_s
    while time.time() < deadline:           # the stream dropped: replay the stored lifecycle
        r = await http.get(f"{url}/tracking-id/{tracking}/status", headers=UA,
                           params={"afterSeq": last_seq} if last_seq is not None else None)
        for e in (r.json() or {}).get("events") or []:
            last_seq = e.get("seq", last_seq)
            if e.get("type") in TERMINAL:
                return _settle(e["type"], e.get("payload") or {})
        await _sleep(1.5)
    raise VerantaError(f"Veranta hasn't settled the order yet (tracking {tracking}); "
                       "check Positions in a minute", code="PENDING")


def _settle(kind: str, payload: dict) -> dict:
    if kind == "MarketOrderCanceled":
        raise VerantaError("Veranta declined the fill (price moved past the slippage limit). "
                           "No position was opened.", code="CANCELED")
    if kind == "Error":
        raise VerantaError(f"Veranta couldn't execute the order: {payload.get('message') or payload}",
                           code=payload.get("code"))
    return payload


async def _sleep(s: float) -> None:
    import asyncio
    await asyncio.sleep(s)


# ---- market data --------------------------------------------------------
CANDLE_RES = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "D"}


class VerantaMarket(MarketSource):
    """Veranta market data in the shape MarketHub reads (see sources.py)."""
    id = "veranta"
    has = {"fetchOHLCV": True}

    def __init__(self, _cfg: dict | None = None):
        super().__init__()
        self.http = httpx.AsyncClient(timeout=15, headers=UA)
        self.by_index: dict[int, dict] = {}
        self._snap: tuple[float, dict] = (0.0, {})
        self.prices: dict[int, tuple[float, float]] = {}    # lazer feed id -> (price, at)

    @staticmethod
    def _sym(p: dict) -> str:
        return f"{p['from']}/USD:USDC"

    @staticmethod
    def tradable(p: dict) -> bool:
        return (p.get("isPairListed") and p.get("to") == "USD" and "_" not in str(p.get("from"))
                and p.get("lazerFeed") and p.get("from") != "USD")

    async def _pairs(self, max_age_s: float = 5.0) -> dict:
        at, d = self._snap
        if time.time() - at > max_age_s or not d:
            r = await self.http.get(f"{settings.veranta_data}/v2/trading")
            d = r.raise_for_status().json()["pairInfos"]
            self._snap = (time.time(), d)
            for p in d.values():
                if int(p["index"]) in self.by_index:
                    self.by_index[int(p["index"])] = p
        return d

    async def refresh_prices(self, wait_s: float = 4.0) -> None:
        """One pass of Veranta's price stream: every listed feed, then close."""
        ids = sorted({int(p["lazerFeed"]["feedId"]) for p in self.by_index.values()})
        if not ids:
            return
        want, got, t0 = set(ids), set(), time.time()
        try:
            async with self.http.stream("GET", f"{settings.veranta_feed}/v1/stream",
                                        params={"price_feed_ids": ",".join(map(str, ids))},
                                        timeout=httpx.Timeout(10, read=wait_s + 2)) as r:
                ev = ""
                async for line in r.aiter_lines():
                    if line.startswith("event:"):
                        ev = line.split(":", 1)[1].strip()
                    elif line.startswith("data:") and ev == "price_update":
                        try:
                            d = json.loads(line[5:])
                        except ValueError:
                            continue
                        for f in d.get("priceFeeds") or []:
                            if f.get("price") is None:
                                continue
                            fid = int(f["priceFeedId"])
                            self.prices[fid] = (float(f["price"]) * 10 ** f.get("exponent", 0), time.time())
                            got.add(fid)
                    if got >= want or time.time() - t0 > wait_s:
                        break
        except httpx.HTTPError:
            pass

    def price(self, p: dict, max_age_s: float = 120) -> float | None:
        hit = self.prices.get(int(p["lazerFeed"]["feedId"]))
        return hit[0] if hit and time.time() - hit[1] < max_age_s else None

    async def live_price(self, p: dict) -> float:
        """Fresh price for one pair, for sizing an order."""
        r = await self.http.get(f"{settings.veranta_feed}/v2/pairs/{p['index']}/price-update-data")
        d = r.raise_for_status().json()
        d = d.get("data", d)
        for leg in ("pro", "core"):
            px = (d.get(leg) or {}).get("price")
            if px:
                return float(px)
        raise VerantaError(f"no live Veranta price for {p['from']}")

    async def load_markets(self, reload: bool = False) -> dict:
        self.markets = {}
        for p in sorted((await self._pairs(0)).values(), key=lambda p: int(p["index"])):
            if not self.tradable(p) or self._sym(p) in self.markets:
                continue
            self.by_index[int(p["index"])] = p
            lev = p.get("leverages") or {}
            self.markets[self._sym(p)] = {
                "id": str(p["index"]), "symbol": self._sym(p), "base": p["from"], "quote": "USD",
                "settle": "USDC", "swap": True, "active": True,
                "limits": {"leverage": {"max": float(lev.get("maxLeverage") or 1)},
                           "amount": {"min": 0.0},
                           "cost": {"min": float(p.get("minLevPosUSDC") or 0)}},
                "precision": {"amount": 1e-8, "price": 1e-8},
                "info": {"name": str(p["index"]),
                         "tradfi": (p.get("feed", {}).get("attributes", {}).get("assetType") != "crypto")},
            }
        await self.refresh_prices()
        return self.markets

    def market_of(self, symbol: str) -> dict:
        return self.by_index[int(self.markets[symbol]["id"])]

    async def fetch_funding_rates(self, symbols=None) -> dict:
        out = {}
        for p in (await self._pairs()).values():
            sym = self._sym(p)
            if sym in self.markets and self.markets[sym]["id"] == str(p["index"]):
                fr = p.get("fundingRate") or {}
                # percent per hour, positive = that side pays (the long rate is reported)
                out[sym] = {"symbol": sym, "fundingRate": float(fr.get("long") or 0) / 100,
                            "interval": "1h", "markPrice": self.price(p), "info": {}}
        return out

    async def fetch_tickers(self, symbols=None) -> dict:
        await self._pairs()
        await self.refresh_prices()
        out = {}
        for sym, m in self.markets.items():
            p = self.by_index[int(m["id"])]
            px = self.price(p)
            out[sym] = {"symbol": sym, "last": px, "close": px,
                        "quoteVolume": float(p.get("decayedVol") or 0), "percentage": None}
        return out

    def spread_p(self, p: dict) -> float:
        return float(p.get("spreadP") or 0) / 100

    async def fetch_order_book(self, symbol: str, limit: int = 50) -> dict:
        """No book: one level each side at the feed price +/- the pair spread,
        as deep as the pool will take on that side."""
        p = self.market_of(symbol)
        px = self.price(p, 10) or await self.live_price(p)
        sp = self.spread_p(p)
        liq = p.get("liquidity") or {}
        return {"bids": [[px * (1 - sp), float(liq.get("sell") or 0) / px]],
                "asks": [[px * (1 + sp), float(liq.get("buy") or 0) / px]],
                "timestamp": int(time.time() * 1000)}

    async def fetch_ohlcv(self, symbol: str, timeframe: str = "1h", since: int | None = None,
                          limit: int | None = None) -> list[list]:
        p = self.market_of(symbol)
        step = TF_S[timeframe]
        res = CANDLE_RES.get(timeframe, "D")
        end = int(time.time())
        start = since // 1000 if since else end - (limit or 500) * step
        if limit:
            end = min(end, start + limit * step)
        r = await self.http.get(f"{settings.veranta_feed}/v1/shims/tradingview/history", params={
            "symbol": p["feed"]["attributes"]["symbol"], "resolution": res, "from": start, "to": end})
        rows = sorted([c["time"], float(c["open"]), float(c["high"]), float(c["low"]),
                       float(c["close"]), 0.0] for c in r.raise_for_status().json() or [])
        if timeframe == "1w":
            from .sources import weekly
            rows = weekly(rows)
        return rows

    async def live_stats(self, vm) -> dict:
        p = self.by_index.get(int(vm.native))
        if not p:
            return {}
        coin = p.get("coinOI") or {}
        return {"mark": self.price(p), "index": self.price(p),
                "oi_base": float(coin.get("long") or 0) + float(coin.get("short") or 0),
                "next_funding_ms": None}

    async def close(self) -> None:
        await self.http.aclose()


def checksum(a: str) -> str:
    return to_checksum_address(a)
