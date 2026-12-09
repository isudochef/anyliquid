"""Perpl (perpl.xyz): on-chain order book on Monad, AUSD collateral, isolated
margin. Market data, request signing and API-key enrollment.

Facts (docs.perpl.xyz + live API, 2026-11-27):
  - REST https://app.perpl.xyz/api, no ccxt. Prices and sizes are integers
    scaled by each market's price_decimals / size_decimals.
  - MarketConfig.initial_margin / maintenance_margin are LEVERAGE in hundredths
    (BTC 1500 = 15x max, maintenance at 25x = 4%): maintenance > initial in
    every market, which only makes sense read that way.
  - Funding: `rate` in micros (1e-6) per funding interval (~43 min,
    funding_interval_sec); positive = longs pay.
  - Trading keys: Ed25519, enrolled once with the wallet's EIP-712 signature,
    scope trade. They can never withdraw. Every request is signed.
  - The Exchange contract credits msg.sender only (createAccount /
    depositCollateral, no deposit-for), so the user's own wallet deposits.
"""

import asyncio
import base64
import hashlib
import secrets
import time

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from eth_account.messages import _hash_eip191_message, encode_typed_data

from ..config import settings
from .sources import MarketSource, weekly, window

CHAIN_ID = 143
EXCHANGE = "0x34B6552d57a35a1D042CcAe1951BD1C370112a6F"
AUSD = "0x00000000eFE302BEAA2b3e6e1b18d08D69a9012a"
AUSD_DECIMALS = 6
CONTEXT_TTL_S = 300

# Exchange contract selectors (perpl-sdk 0.2.11 abi/dex/Exchange.json)
_SIGS = {"createAccount": "createAccount(uint256)",
         "depositCollateral": "depositCollateral(uint256)",
         "withdrawCollateral": "withdrawCollateral(uint256)",
         "allowOrderForwarding": "allowOrderForwarding(bool)",
         "getAccountByAddr": "getAccountByAddr(address)"}


def _selector(sig: str) -> str:
    from eth_utils import keccak
    return "0x" + keccak(text=sig)[:4].hex()


SEL = {k: _selector(v) for k, v in _SIGS.items()}

# OrderType / OrderFlags / OrderStatus (types-and-errors)
OPEN_LONG, OPEN_SHORT, CLOSE_LONG, CLOSE_SHORT = 1, 2, 3, 4
CANCEL = 5
GTE_MARK, LTE_MARK = 3, 4          # trigger conditions (tpc) on the mark price
FLAG_IOC = 4
ST_FILLED, ST_CANCELED, ST_EXPIRED, ST_FAILED = 4, 5, 6, 7
FINAL = {ST_FILLED, ST_CANCELED, ST_EXPIRED, ST_FAILED}
REASONS = {1: "amount exceeds available balance", 2: "account frozen", 10: "close order exceeds position",
           11: "close order doesn't match the position", 12: "exchange not operational",
           17: "order under the minimum", 32: "request id too low", 34: "order forwarding not allowed",
           38: "size exceeds what's available", 40: "price out of range", 42: "size out of range",
           44: "settlement failed", 53: "market insolvent", 37: "order would make the account insolvent"}
FAILURES = {1: "insufficient balance", 2: "insufficient collateral", 4: "no position to close",
            7: "reference price stale", 8: "loss on fill exceeds limit"}


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def amount(raw: str | int | None) -> float:
    return int(raw or 0) / 10 ** AUSD_DECIMALS


# ---- market data --------------------------------------------------------
_ctx: tuple[float, dict] | None = None


async def context(c: httpx.AsyncClient | None = None) -> dict:
    global _ctx
    if _ctx and time.time() - _ctx[0] < CONTEXT_TTL_S:
        return _ctx[1]
    own = c is None
    c = c or httpx.AsyncClient(timeout=15)
    try:
        d = (await c.get(f"{settings.perpl_api}/v1/pub/context")).raise_for_status().json()
    finally:
        if own:
            await c.aclose()
    _ctx = (time.time(), d)
    return d


def scale_px(m: dict, p) -> float:
    return float(p or 0) / 10 ** m["config"]["price_decimals"]


def scale_sz(m: dict, s) -> float:
    return float(s or 0) / 10 ** m["config"]["size_decimals"]


def max_leverage(m: dict) -> float:
    return float(m["config"]["initial_margin"]) / 100


def maintenance_fraction(m: dict) -> float:
    return 100 / float(m["config"]["maintenance_margin"])


def funding_h(m: dict, rate_micros) -> float:
    """Hourly funding fraction from a per-interval rate in micros."""
    iv = float(m.get("funding_interval_sec") or 3600)
    return float(rate_micros or 0) / 1e6 / (iv / 3600)


class PerplMarket(MarketSource):
    """Perpl market data in the shape MarketHub reads (see sources.py)."""
    id = "perpl"

    def __init__(self, _cfg: dict | None = None):
        super().__init__()
        self.http = httpx.AsyncClient(timeout=10)
        self.by_id: dict[int, dict] = {}        # market_id -> Perpl market

    def _sym(self, m: dict) -> str:
        return f"{m['name']}/USD:AUSD"

    async def load_markets(self, reload: bool = False) -> dict:
        ctx = await context(self.http)
        self.markets = {}
        for m in ctx["markets"]:
            if not m["config"].get("is_open"):
                continue
            self.by_id[m["id"]] = m
            sz_step = 10 ** -m["config"]["size_decimals"]
            self.markets[self._sym(m)] = {
                "id": str(m["id"]), "symbol": self._sym(m), "base": m["name"], "quote": "USD",
                "settle": "AUSD", "swap": True, "active": True,
                "limits": {"leverage": {"max": max_leverage(m)}, "amount": {"min": sz_step},
                           "cost": {"min": amount(m["config"].get("min_settle_amount"))}},
                "precision": {"amount": sz_step, "price": 10 ** -m["config"]["price_decimals"]},
                "info": {"name": str(m["id"]), "market": m},
            }
        return self.markets

    def market_of(self, symbol: str) -> dict:
        return self.markets[symbol]["info"]["market"]

    async def _ticker(self) -> dict:
        return (await self.http.get(f"{settings.perpl_api}/v1/market-data/ticker")).raise_for_status().json()["d"]

    async def head_block(self) -> int:
        """The latest block as Perpl's API sees it (ticker sequence number)."""
        return int((await self.http.get(f"{settings.perpl_api}/v1/market-data/ticker"))
                   .raise_for_status().json()["sn"])

    async def fetch_funding_rates(self, symbols=None) -> dict:
        now_ms = int(time.time() * 1000)
        d = (await self.http.get(f"{settings.perpl_api}/v1/market-data/funding/"
                                 f"{now_ms - 3 * 3600_000}-{now_ms}")).raise_for_status().json()["d"]
        tick = await self._ticker()
        out = {}
        for sym, mk in self.markets.items():
            m = mk["info"]["market"]
            ev = (d.get(str(m["id"])) or [None])[-1]
            st = tick.get(str(m["id"])) or {}
            iv_h = float(m.get("funding_interval_sec") or 3600) / 3600
            out[sym] = {"symbol": sym, "fundingRate": float(ev["rate"]) / 1e6 if ev else None,
                        "interval": f"{iv_h * 60:.4f}m", "markPrice": scale_px(m, st.get("mrk")) or None,
                        "info": {}}
        return out

    async def fetch_tickers(self, symbols=None) -> dict:
        tick = await self._ticker()
        out = {}
        for sym, mk in self.markets.items():
            m = mk["info"]["market"]
            st = tick.get(str(m["id"]))
            if not st:
                continue
            last, prev = scale_px(m, st.get("mrk") or st.get("lst")), scale_px(m, st.get("prv"))
            out[sym] = {"symbol": sym, "last": last, "close": last,
                        "quoteVolume": amount(st.get("dva")),
                        "percentage": (last / prev - 1) * 100 if prev else None}
        return out

    async def fetch_order_book(self, symbol: str, limit: int = 50) -> dict:
        m = self.market_of(symbol)
        b = (await self.http.get(f"{settings.perpl_api}/v1/market-data/{m['id']}/book",
                                 params={"levels": max(1, min(int(limit or 50), 100))})).raise_for_status().json()
        return {"bids": [[scale_px(m, l["p"]), scale_sz(m, l["s"])] for l in b.get("bid") or []],
                "asks": [[scale_px(m, l["p"]), scale_sz(m, l["s"])] for l in b.get("ask") or []],
                "timestamp": (b.get("at") or {}).get("t")}

    has = {"fetchOHLCV": True}

    async def fetch_ohlcv(self, symbol: str, timeframe: str = "1h", since: int | None = None,
                          limit: int | None = None) -> list[list]:
        """Perpl has no weekly candles: weeks are built from daily ones."""
        wk = timeframe == "1w"
        tf, n = ("1d", (limit or 300) * 7) if wk else (timeframe, limit)
        step, start, end = window(tf, since, n, 1024)
        mid = int(self.markets[symbol]["id"])
        m = self.by_id[mid]
        r = await self.http.get(f"{settings.perpl_api}/v1/market-data/{mid}/candles/{step}/{start}-{end}")
        rows = sorted([c["t"], scale_px(m, c["o"]), scale_px(m, c["h"]), scale_px(m, c["l"]),
                       scale_px(m, c["c"]), float(c.get("v") or 0) / 1e6]
                      for c in r.raise_for_status().json().get("d") or [])
        return weekly(rows) if wk else rows

    async def live_stats(self, vm) -> dict:
        m = self.by_id.get(int(vm.native))
        st = (await self._ticker()).get(vm.native) or {}
        if not m:
            return {}
        mark = scale_px(m, st.get("mrk")) or None
        oi = scale_sz(m, st.get("oi"))
        iv = float(m.get("funding_interval_sec") or 3600)
        nxt = (int(time.time() // iv) + 1) * iv * 1000          # cadence only; exact block unknown
        return {"mark": mark, "index": scale_px(m, st.get("orl")) or None,
                "oi_usd": oi * mark if mark else None, "next_funding_ms": int(nxt)}

    async def close(self) -> None:
        await self.http.aclose()


# ---- signed requests -----------------------------------------------------
class PerplKey:
    """An enrolled trading key: Ed25519 secret + the opaque X-API-Key token."""

    def __init__(self, secret_hex: str, api_key: str = ""):
        self.sk = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(secret_hex.removeprefix("0x")))
        self.api_key = api_key

    @staticmethod
    def new() -> tuple["PerplKey", str]:
        raw = secrets.token_bytes(32)
        return PerplKey(raw.hex()), raw.hex()

    @property
    def public_hex(self) -> str:
        return "0x" + self.sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    def sign(self, data: bytes) -> bytes:
        return self.sk.sign(data)

    def headers(self, method: str, target: str, body: bytes = b"") -> dict:
        ts, nonce = str(int(time.time() * 1000)), b64url(secrets.token_bytes(16))
        canonical = "\n".join([str(CHAIN_ID), method, target, ts, nonce,
                               hashlib.sha256(body).hexdigest()])
        return {"X-API-Key": self.api_key, "X-API-Timestamp": ts, "X-API-Nonce": nonce,
                "X-API-Signature": b64url(self.sign(canonical.encode())),
                **({"Content-Type": "application/json"} if body else {})}


class PerplHTTPError(RuntimeError):
    def __init__(self, status: int, text: str):
        super().__init__(f"Perpl {status}: {text[:200]}")
        self.status = status


async def signed(c: httpx.AsyncClient, key: PerplKey, method: str, target: str,
                 body: bytes = b"") -> dict | None:
    """`target` is the path after /api, query string included, exactly as sent."""
    for attempt in range(3):
        r = await c.request(method, settings.perpl_api + target, content=body or None,
                            headers=key.headers(method, target, body))
        if r.status_code == 429 and attempt < 2:
            await asyncio.sleep(1 + attempt)
            continue
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise PerplHTTPError(r.status_code, r.text)
        return r.json()
    raise PerplHTTPError(429, "rate limited")


# ---- profile + enrollment -----------------------------------------------
async def signin_payload(address: str) -> dict:
    """Perpl's sign-in message (SIWE-style, accepts their terms of use). The
    first sign-in creates the wallet's profile; API keys can only be enrolled
    for a profile that exists. No invite code needed (checked 2026-11-27)."""
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{settings.perpl_api}/v1/auth/payload",
                         json={"chain_id": CHAIN_ID, "address": address})
    if r.status_code != 200:
        raise PerplHTTPError(r.status_code, r.text)
    return r.json()


async def signin(address: str, payload: dict, signature: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{settings.perpl_api}/v1/auth/connect",
                         json={**payload, "address": address, "chain_id": CHAIN_ID,
                               "signature": signature})
    if r.status_code == 451:
        raise PerplHTTPError(451, "Perpl isn't available in your region")
    if r.status_code in (418, 423):
        raise PerplHTTPError(r.status_code, "Perpl wants an access code for this wallet")
    if r.status_code != 200:
        raise PerplHTTPError(r.status_code, r.text)
    return r.json()


def _for_wallet(td: dict) -> dict:
    """The payload as a browser wallet signs it: viem derives the domain types
    itself and wants chainId as a number. Same digest."""
    dom = {**td["domain"], "chainId": int(str(td["domain"]["chainId"]), 0)}
    types = {k: v for k, v in td["types"].items() if k != "EIP712Domain"}
    return {"domain": dom, "types": types, "primaryType": td["primaryType"], "message": td["message"]}


def typed_digest(td: dict) -> bytes:
    full = {**td, "domain": {**td["domain"], "chainId": int(str(td["domain"]["chainId"]), 0)}}
    return _hash_eip191_message(encode_typed_data(full_message=full))


async def enrollment_payload(address: str, key: PerplKey, label: str) -> tuple[dict, str, dict]:
    """(typed data as Perpl returned it, mac, the same typed data for the wallet)."""
    body = {"chain_id": CHAIN_ID, "address": address, "public_key": key.public_hex,
            "scope_mask": 3, "label": label}
    if settings.perpl_builder_id and settings.perpl_builder_fee_per_100k:
        body.update(builder_id=settings.perpl_builder_id,
                    max_builder_fee_per_100k=settings.perpl_builder_fee_per_100k)
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{settings.perpl_api}/v1/api-key/payload", json=body)
    if r.status_code != 200:
        raise PerplHTTPError(r.status_code, r.text)
    d = r.json()
    return d["typed_data"], d["mac"], _for_wallet(d["typed_data"])


async def enroll(address: str, key: PerplKey, td: dict, mac: str, wallet_sig: str) -> str:
    """Returns the X-API-Key token."""
    pop = "0x" + key.sign(typed_digest(td)).hex()
    body = {"chain_id": CHAIN_ID, "address": address, "typed_data": td, "mac": mac,
            "signature": wallet_sig, "pop_signature": pop}
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{settings.perpl_api}/v1/api-key/enroll", json=body)
    if r.status_code != 200:
        raise PerplHTTPError(r.status_code, r.text)
    d = r.json()
    info = d.get("api_key") if isinstance(d.get("api_key"), dict) else d
    return info["api_key"]
