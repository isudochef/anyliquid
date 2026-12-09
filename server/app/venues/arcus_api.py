"""Arcus (dYdX Labs x Robinhood) venue facts, market data and request signing.

Docs: https://docs.arcus.xyz (REST + WebSocket). Verified against mainnet
2026-11-30:

  chain        Robinhood Chain (4663, Arbitrum Orbit), collateral USDG (6 dp
               on-chain; the engine counts "quote quantums" at 9 dp)
  markets      GET /v1/markets: 87 perps (crypto, US equities, commodities,
               indices), one hourly funding, CLOB with tick tiers
  access       perps are invite-only: an address without access gets 403
               "address not on access whitelist" on every account read and
               write (GET /v1/account included, no key needed to check). One
               invite code per wallet, POST /v1/affiliate/redeemInvite.
  keys         Ed25519, registered by the wallet's EIP-712 "Arcus API Key"
               signature (POST /v1/createApiKey, up to 180 days). Public keys
               from createApiKey are trade-only: they can never withdraw.
  signing      orders: ed25519 over a compact key-sorted payload ("Scheme 1");
               setLeverage / referral calls: ed25519(ts + action + body)
               ("Scheme 2"); X-API-Key / X-Timestamp (ns) / X-Signature.
  deposit      USDG -> PaxosDepositProxy.initiateDeposit-style call that
               credits any `owner` (Fun, Arcus's own deposit flow, calls it
               from a Relay fill; seen on-chain). So one Relay quote with
               destination calls (approve + deposit) funds the account: no
               wallet transaction on Robinhood Chain.
  withdraw     wallet EIP-712 "Arcus Withdraw" (to self only) -> USDG in the
               user's Robinhood Chain wallet within seconds -> Relay back.
"""

import json
import secrets
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..config import settings
from .sources import MarketSource, window

CHAIN_ID = 4663
USDG = "0x5fc5360d0400a0fd4f2af552add042d716f1d168"     # Relay's USDG on Robinhood Chain
USDG_DECIMALS = 6
QUOTE_DECIMALS = 9                                       # engine quote quantums
# Arcus says to re-read these before every deposit (docs: "Deposit contract
# addresses can change"); deposit() checks the proxy still points at the vault
# and token below and refuses otherwise.
BRIDGE_VAULT = "0x14b107cf534239c59571b066cb6497a321da897c"   # docs: POST /v1/withdraw domain
DEPOSIT_PROXY = "0xd42c46c7bad6a54b38395f846b09981ce75fb8e2"  # PaxosDepositProxy (mainnet)
# (owner, accountIndex, token, amount, 1): the selector and trailing flag Fun
# uses on every Relay-routed deposit (2026-11-30, 20 of 20 sampled)
DEPOSIT_SEL = "0x277f8fe0"
PROXY_VAULT_SEL, PROXY_TOKEN_SEL = "0xac03e9f0", "0x2495a599"   # bridgeVault(), underlyingToken()
KEY_DAYS = 180                                           # longest validUntil Arcus allows
NO_ACCESS = "access whitelist"
FINAL = {"FILLED", "CANCELED", "CANCELLED", "REJECTED", "EXPIRED"}

UA = {"User-Agent": "anyliquid/1.0", "Content-Type": "application/json"}


class ArcusHTTPError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status, self.message = status, message


def canon(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True)


def dstr(d: Decimal) -> str:
    """Decimal -> plain string ('0.0001', never '1E-4')."""
    s = format(d.normalize(), "f")
    return s if s not in ("-0", "") else "0"


def tick_for(m: dict, price: Decimal) -> Decimal:
    """The tick a price must be a multiple of: its band in tickTiers (coarser
    at higher prices), else the market tickSize."""
    for t in m.get("tickTiers") or []:
        if t.get("upToPrice") is None or price <= Decimal(t["upToPrice"]):
            return Decimal(t["tick"])
    return Decimal(m["tickSize"])


def snap_price(m: dict, price: float, side: str) -> Decimal:
    """Round a protective IOC price to its tick, toward the book (buy down,
    sell up) so it never crosses further than asked."""
    px = Decimal(str(price))
    tick = tick_for(m, px)
    return (px / tick).to_integral_value(ROUND_DOWN if side == "buy" else ROUND_UP) * tick


def to_ticks(m: dict, price: Decimal) -> int:
    n = price / Decimal(m["tickSize"])
    if n != n.to_integral_value():
        raise ValueError(f"{price} is not a multiple of {m['tickSize']}")
    return int(n)


def to_quantums(m: dict, qty: Decimal) -> int:
    n = qty / Decimal(m["stepSize"])
    if n != n.to_integral_value():
        raise ValueError(f"{qty} is not a multiple of {m['stepSize']}")
    return int(n)


def floor_qty(m: dict, qty: float) -> Decimal:
    step = Decimal(m["stepSize"])
    return (Decimal(str(qty)) / step).to_integral_value(ROUND_DOWN) * step


def max_leverage(m: dict) -> float:
    """Leverage that is valid around the clock: equity perps ask for more
    initial margin while their underlying market is closed."""
    imf = max(float(m.get("initialMarginFraction") or 0.1),
              float(m.get("offHoursInitialMarginFraction") or 0))
    return max(1.0, round(1 / imf, 2))


def quote_units(amount_usd: float) -> int:
    """$ -> engine quote quantums, floored to whole USDG cents-of-cents (6 dp),
    so what leaves the engine is exactly representable on-chain."""
    micro = int(Decimal(str(amount_usd)) * 10 ** USDG_DECIMALS)
    return micro * 10 ** (QUOTE_DECIMALS - USDG_DECIMALS)


# ---- market data --------------------------------------------------------
class ArcusMarket(MarketSource):
    """Arcus market data in the shape MarketHub reads (see sources.py)."""
    id = "arcus"

    def __init__(self, _cfg: dict | None = None):
        super().__init__()
        self.http = httpx.AsyncClient(timeout=10, headers=UA)
        self.by_id: dict[int, dict] = {}
        self._snap: tuple[float, list] = (0.0, [])

    @staticmethod
    def _sym(m: dict) -> str:
        return f"{m['baseAsset']}/USD:USDG"

    async def _markets(self, max_age_s: float = 3.0) -> list[dict]:
        at, ms = self._snap
        if time.time() - at > max_age_s or not ms:
            r = await self.http.get(f"{settings.arcus_api}/v1/markets")
            ms = r.raise_for_status().json()["markets"]
            self._snap = (time.time(), ms)
            for m in ms:                       # keep tiers, marks, IMFs current
                if m["marketId"] in self.by_id:
                    self.by_id[m["marketId"]] = m
        return ms

    async def load_markets(self, reload: bool = False) -> dict:
        self.markets = {}
        for m in await self._markets(0):
            if m.get("type") != "PERPETUAL":
                continue
            self.by_id[m["marketId"]] = m
            step = float(m["stepSize"])
            self.markets[self._sym(m)] = {
                "id": str(m["marketId"]), "symbol": self._sym(m), "base": m["baseAsset"],
                "quote": "USD", "settle": "USDG", "swap": True,
                "active": m.get("status") == "ONLINE",
                "limits": {"leverage": {"max": max_leverage(m)},
                           "amount": {"min": max(step, float(m.get("minOrderSize") or 0))},
                           "cost": {"min": float(m.get("minOrderNotional") or 0)}},
                "precision": {"amount": step, "price": float(m["tickSize"])},
                "info": {"name": str(m["marketId"]), "tradfi": m.get("category") != "CRYPTO",
                         "dayNtlVlm": m.get("volume24hNotional")},
            }
        return self.markets

    def market_of(self, symbol: str) -> dict:
        return self.by_id[int(self.markets[symbol]["id"])]

    async def fetch_funding_rates(self, symbols=None) -> dict:
        out = {}
        for m in await self._markets():
            sym = self._sym(m)
            if sym in self.markets:
                out[sym] = {"symbol": sym, "fundingRate": float(m.get("fundingRate") or 0),
                            "interval": "1h", "markPrice": float(m.get("markPrice") or 0) or None,
                            "info": {}}
        return out

    async def fetch_tickers(self, symbols=None) -> dict:
        out = {}
        for m in await self._markets():
            sym = self._sym(m)
            if sym not in self.markets:
                continue
            last = float(m.get("markPrice") or m.get("lastTradePrice") or 0) or None
            ch = m.get("priceChange24h")
            out[sym] = {"symbol": sym, "last": last, "close": last,
                        "quoteVolume": float(m.get("volume24hNotional") or 0),
                        "percentage": float(ch) * 100 if ch is not None else None}
        return out

    async def fetch_order_book(self, symbol: str, limit: int = 50) -> dict:
        m = self.market_of(symbol)
        r = await self.http.get(f"{settings.arcus_api}/v1/l2OrderBook/{m['marketDisplayName']}",
                                params={"nLevels": max(1, min(int(limit or 50), 100))})
        b = r.raise_for_status().json()
        return {"bids": [[float(p), float(q)] for p, q in b.get("bids") or []],
                "asks": [[float(p), float(q)] for p, q in b.get("asks") or []],
                "timestamp": (b.get("timestamp") or 0) // 1000}

    has = {"fetchOHLCV": True}

    async def fetch_ohlcv(self, symbol: str, timeframe: str = "1h", since: int | None = None,
                          limit: int | None = None) -> list[list]:
        """[[ms, o, h, l, c, v]] oldest first (oracle-priced bars, gap-filled)."""
        _, start, end = window(timeframe, since, limit, 1500)
        m = self.market_of(symbol)
        r = await self.http.get(f"{settings.arcus_api}/v1/candles", params={
            "market": m["marketDisplayName"], "timeframe": timeframe,
            "from": start * 1000, "to": end * 1000})
        rows = [[c["openTime"] // 1000, float(c["open"]), float(c["high"]), float(c["low"]),
                 float(c["close"]), float(c.get("volume") or 0)]
                for c in r.raise_for_status().json().get("candles") or []]
        return sorted(rows)

    async def live_stats(self, vm) -> dict:
        m = next((x for x in await self._markets() if str(x["marketId"]) == vm.native), None)
        if not m:
            return {}
        return {"mark": float(m.get("markPrice") or 0) or None,
                "index": float(m.get("oraclePrice") or 0) or None,
                "oi_base": float(m.get("openInterest") or 0),
                "next_funding_ms": int(m.get("nextFundingAt") or 0) * 1000 or None}

    async def close(self) -> None:
        await self.http.aclose()


# ---- keys and signed requests ---------------------------------------------
class ArcusKey:
    """A registered trading key: Ed25519 secret; its public half is the X-API-Key."""

    def __init__(self, secret_hex: str):
        self.sk = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(secret_hex.removeprefix("0x")))

    @staticmethod
    def new() -> tuple["ArcusKey", str]:
        raw = secrets.token_bytes(32)
        return ArcusKey(raw.hex()), raw.hex()

    @property
    def public_hex(self) -> str:
        return self.sk.public_key().public_bytes_raw().hex()

    def sign_hex(self, msg: str) -> str:
        return self.sk.sign(msg.encode()).hex()


def _err(r: httpx.Response) -> str:
    try:
        d = r.json()
        return str(d.get("error") or d.get("message") or d.get("rejectReason") or d)[:300]
    except Exception:
        return r.text[:300]


async def get(http: httpx.AsyncClient, path: str, params: dict | None = None) -> dict:
    r = await http.get(f"{settings.arcus_api}{path}", params=params, headers=UA)
    if r.status_code >= 400:
        raise ArcusHTTPError(r.status_code, _err(r))
    return r.json()


async def account(http: httpx.AsyncClient, address: str, index: int = 0) -> tuple[str, dict | None]:
    """('ok', account) | ('empty', None): access but nothing deposited yet |
    ('no_access', None): the address can't trade perps (needs an invite code)."""
    try:
        return "ok", await get(http, "/v1/account", {"address": address.lower(), "accountIndex": index})
    except ArcusHTTPError as e:
        if e.status == 403 and NO_ACCESS in e.message:
            return "no_access", None
        if e.status == 404:
            return "empty", None
        raise


async def signed_order(http: httpx.AsyncClient, key: ArcusKey, path: str, payload: str,
                       body: dict, ts: int, address: str) -> tuple[int, dict]:
    """Scheme 1: the signature is over the typed payload itself."""
    r = await http.post(f"{settings.arcus_api}{path}", params={"address": address},
                        content=canon(body), headers={**UA, "X-API-Key": key.public_hex,
                                                      "X-Timestamp": str(ts),
                                                      "X-Signature": key.sign_hex(payload)})
    try:
        d = r.json()
    except Exception:
        d = {"error": r.text[:300]}
    return r.status_code, d


def cancel_payload(address: str, m: dict, order_id: str, ts: int) -> str:
    """cancelOrder's signed bytes (op 2), by server order id."""
    return f'{{"ad":"{address.lower()}","ai":0,"ct":{ts},"id":"{order_id}","m":{m["marketId"]},"op":2,"v":1}}'


async def signed_batch(http: httpx.AsyncClient, key: ArcusKey, body: dict, ts: int,
                       address: str) -> tuple[int, dict]:
    """batchPlaceOrders: each order carries its own signature; the header one
    must be present but isn't verified (Arcus docs), so it repeats the first."""
    r = await http.post(f"{settings.arcus_api}/v1/batchPlaceOrders", params={"address": address},
                        content=canon(body), headers={**UA, "X-API-Key": key.public_hex,
                                                      "X-Timestamp": str(ts),
                                                      "X-Signature": body["orders"][0]["signature"]})
    try:
        d = r.json()
    except Exception:
        d = {"error": r.text[:300]}
    return r.status_code, d


async def signed_call(http: httpx.AsyncClient, key: ArcusKey, path: str, body: dict | None,
                      address: str, method: str = "POST") -> dict:
    """Scheme 2: ed25519(timestamp + action + canonical body)."""
    ts = time.time_ns()
    action = path.rstrip("/").rsplit("/", 1)[-1]
    msg = f"{ts}{action}" + (canon(body) if body is not None else "")
    r = await http.request(method, f"{settings.arcus_api}{path}", params={"address": address},
                           content=canon(body) if body is not None else None,
                           headers={**UA, "X-API-Key": key.public_hex, "X-Timestamp": str(ts),
                                    "X-Signature": key.sign_hex(msg)})
    if r.status_code >= 400:
        raise ArcusHTTPError(r.status_code, _err(r))
    return r.json() if r.content else {}


def order_payload(address: str, m: dict, side: str, price: Decimal, qty: Decimal,
                  reduce_only: bool, good_til_us: int, ts: int, client_id: str, op: int = 1) -> str:
    """placeOrder's signed bytes: alphabetical keys, no whitespace, IOC (t=2).
    op 4 (placeUntriggered) signs a TP/SL leg: same fields, so a TP/SL
    signature can't be replayed as a plain order."""
    return (f'{{"ad":"{address.lower()}","ai":0,"c":"{client_id}","ct":{ts},'
            f'"g":{good_til_us * 1000},"m":{m["marketId"]},"op":{op},"p":{to_ticks(m, price)},'
            f'"q":{to_quantums(m, qty)},"r":{1 if reduce_only else 0},'
            f'"s":{0 if side == "buy" else 1},"t":2,"v":1}}')


# ---- wallet-signed typed data (sent to the browser) ------------------------
def api_key_typed_data(key: ArcusKey, name: str, valid_until_ms: int, nonce: str) -> dict:
    """What the wallet signs to register a trade-only key (createApiKey)."""
    return {"domain": {"name": "Arcus API Key", "version": "1", "chainId": CHAIN_ID},
            "types": {"CreateApiKey": [
                {"name": "apiWalletName", "type": "string"},
                {"name": "apiWalletPublicKey", "type": "string"},
                {"name": "validUntil", "type": "uint256"},
                {"name": "nonce", "type": "string"},
                {"name": "accountIndex", "type": "uint8"}]},
            "primaryType": "CreateApiKey",
            "message": {"apiWalletName": name, "apiWalletPublicKey": key.public_hex,
                        "validUntil": valid_until_ms, "nonce": nonce, "accountIndex": 0}}


def withdraw_typed_data(address: str, quantums: int, nonce: str) -> dict:
    return {"domain": {"name": "Arcus Withdraw", "version": "1", "chainId": CHAIN_ID,
                       "verifyingContract": BRIDGE_VAULT},
            "types": {"Withdraw": [
                {"name": "ethereumAddress", "type": "address"},
                {"name": "accountIndex", "type": "uint8"},
                {"name": "amount", "type": "uint256"},
                {"name": "nonce", "type": "string"}]},
            "primaryType": "Withdraw",
            "message": {"ethereumAddress": address, "accountIndex": 0, "amount": quantums,
                        "nonce": nonce}}


def full_typed(td: dict) -> dict:
    """Browser typed data (viem shape) -> eth_account full message."""
    fields = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
              {"name": "chainId", "type": "uint256"}]
    if "verifyingContract" in td["domain"]:
        fields.append({"name": "verifyingContract", "type": "address"})
    return {**td, "types": {"EIP712Domain": fields, **td["types"]}}


def rsv(sig_hex: str) -> dict:
    b = bytes.fromhex(sig_hex.removeprefix("0x"))
    v = b[64] if b[64] >= 27 else b[64] + 27
    return {"r": "0x" + b[:32].hex(), "s": "0x" + b[32:64].hex(), "v": hex(v)}


def deposit_calls(owner: str, units: int) -> list[dict]:
    """Destination calls for the Relay fill on Robinhood Chain: approve the
    proxy, then deposit `units` USDG for `owner` (accountIndex 0)."""
    w = lambda x: hex(x)[2:].rjust(64, "0")
    a = lambda x: x.lower().removeprefix("0x").rjust(64, "0")
    return [{"to": USDG, "value": "0", "data": "0x095ea7b3" + a(DEPOSIT_PROXY) + w(units)},
            {"to": DEPOSIT_PROXY, "value": "0",
             "data": DEPOSIT_SEL + a(owner) + w(0) + a(USDG) + w(units) + w(1)}]
