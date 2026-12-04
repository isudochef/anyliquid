"""Katana Perps (by the IDEX team) venue facts, market data and request signing.

Docs: https://api-docs-v1-perps.katana.network, docs-perps.katana.network, SDK
github.com/katanaperps/katana-perps-sdk-js. Verified against mainnet 2026-12-04:

  chain        Katana (747474, Polygon CDK L2), collateral vbUSDC (6 dp on-chain,
               the exchange counts 8 dp "pips"). Off-chain matching, on-chain
               settlement in the Exchange contract.
  markets      GET /v1/markets: 10 crypto perps, cross margin, 8-hourly funding,
               taker 0.019% / maker 0.00475%. Market orders are capped by the
               exchange at marketOrderExecutionPriceLimit (0.3%) from index.
  api account  our own API key + secret (created in the Katana Perps web app):
               HMAC-SHA256 over the query string (GET) or the exact JSON body
               (POST/DELETE). Every user's wallet is associated to that account
               with its own signature.
  session key  POST /v1/delegatedKeys, authorised by the wallet (EIP-712
               DelegatedKeyAuthorization), 30 days: signs orders, can never
               deposit or withdraw.
  deposit      Exchange.deposit(quantity, depositorWallet) credits any wallet
               (seen on-chain from third-party senders), so one Relay fill with
               destination calls (approve + deposit) funds the account.
  withdraw     wallet-signed POST /v1/withdrawals. To Katana costs $0.05; the
               built-in Stargate route to Arbitrum costs ~$4, so we withdraw to
               Katana and use Relay from there.
"""

import hashlib
import hmac
import json
import time
import uuid
from decimal import ROUND_DOWN, Decimal
from urllib.parse import urlencode

import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

from ..config import settings
from .sources import MarketSource

CHAIN_ID = 747474
EXCHANGE = "0x62230CeA619F734cc215bB8074bbF07bE4Eb633e"
VBUSDC = "0x203A662b0BD271A6ed5a60EdFbd04bFce608FD36"           # 6 decimals on Katana
DOMAIN = {"name": "KatanaPerps", "version": "2.0.0", "chainId": CHAIN_ID, "verifyingContract": EXCHANGE}
WALLET_MESSAGE = "Sign this free message to prove you control this wallet"
DEPOSIT_SEL = "0x" + keccak(text="deposit(uint256,address)")[:4].hex()
ZERO = "0x0000000000000000000000000000000000000000"
KEY_DAYS = 30
UA = {"User-Agent": "anyliquid/1.0"}
TF = {"1m": "1m", "5m": "5m", "15m": "15m", "1h": "1h", "4h": "4h", "1d": "1d", "1w": "1d"}


class KatanaError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


def pips(x) -> str:
    """Decimal -> Katana's zero-padded 8-dp string ('0.10000000')."""
    return str(Decimal(str(x)).quantize(Decimal("0.00000001"), ROUND_DOWN))


def floor_to(x: float, step: str) -> Decimal:
    s = Decimal(step)
    return (Decimal(str(x)) / s).to_integral_value(ROUND_DOWN) * s


def new_nonce() -> str:
    return str(uuid.uuid1())


def nonce_int(n: str) -> int:
    return int(n.replace("-", ""), 16) & ((1 << 128) - 1)


# ---- authenticated requests -------------------------------------------------
def configured() -> bool:
    return bool(settings.katana_api_key and settings.katana_api_secret)


def _sig(payload: str) -> str:
    return hmac.new(settings.katana_api_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _raise(r: httpx.Response):
    try:
        d = r.json()
        raise KatanaError(r.status_code, str(d.get("code") or ""), str(d.get("message") or d)[:300])
    except ValueError:
        raise KatanaError(r.status_code, "", r.text[:300])


async def get(http: httpx.AsyncClient, path: str, params: dict | None = None, private: bool = False):
    params = dict(params or {})
    headers = dict(UA)
    if private:
        params["nonce"] = new_nonce()
        qs = urlencode(params)
        headers.update({"KP-API-KEY": settings.katana_api_key, "KP-HMAC-SIGNATURE": _sig(qs)})
    else:
        qs = urlencode(params)
        if settings.katana_api_key:
            headers["KP-API-KEY"] = settings.katana_api_key
    r = await http.get(f"{settings.katana_api}{path}" + (f"?{qs}" if qs else ""), headers=headers)
    if r.status_code >= 400:
        _raise(r)
    return r.json()


async def post(http: httpx.AsyncClient, path: str, parameters: dict, signature: str,
               method: str = "POST"):
    body = json.dumps({"parameters": parameters, "signature": signature}, separators=(",", ":"))
    r = await http.request(method, f"{settings.katana_api}{path}", content=body, headers={
        **UA, "Content-Type": "application/json", "KP-API-KEY": settings.katana_api_key,
        "KP-HMAC-SIGNATURE": _sig(body)})
    if r.status_code >= 400:
        _raise(r)
    return r.json() if r.content else {}


# ---- EIP-712 (nonces travel as decimal strings: uint128 overflows JS numbers) ---
def _td(primary: str, fields: list, message: dict) -> dict:
    return {"domain": DOMAIN, "primaryType": primary, "types": {primary: fields}, "message": message}


def association_td(wallet: str, nonce: str) -> dict:
    return _td("WalletAssociation", [{"name": "nonce", "type": "uint128"},
                                     {"name": "wallet", "type": "address"}],
               {"nonce": str(nonce_int(nonce)), "wallet": wallet})


def delegate_td(delegate: str, nonce: str) -> dict:
    return _td("DelegatedKeyAuthorization", [{"name": "nonce", "type": "uint128"},
                                             {"name": "delegatedPublicKey", "type": "address"},
                                             {"name": "message", "type": "string"}],
               {"nonce": str(nonce_int(nonce)), "delegatedPublicKey": delegate, "message": WALLET_MESSAGE})


def withdrawal_td(wallet: str, nonce: str, quantity: str, max_fee: str) -> dict:
    return _td("Withdrawal", [{"name": "nonce", "type": "uint128"}, {"name": "wallet", "type": "address"},
                              {"name": "quantity", "type": "string"},
                              {"name": "maximumGasFee", "type": "string"},
                              {"name": "bridgeAdapter", "type": "address"},
                              {"name": "bridgeAdapterPayload", "type": "bytes"}],
               {"nonce": str(nonce_int(nonce)), "wallet": wallet, "quantity": quantity,
                "maximumGasFee": max_fee, "bridgeAdapter": ZERO, "bridgeAdapterPayload": "0x"})


ORDER_FIELDS = [
    {"name": "nonce", "type": "uint128"}, {"name": "wallet", "type": "address"},
    {"name": "marketSymbol", "type": "string"}, {"name": "orderType", "type": "uint8"},
    {"name": "orderSide", "type": "uint8"}, {"name": "quantity", "type": "string"},
    {"name": "limitPrice", "type": "string"}, {"name": "triggerPrice", "type": "string"},
    {"name": "triggerType", "type": "uint8"}, {"name": "callbackRate", "type": "string"},
    {"name": "conditionalOrderId", "type": "uint128"}, {"name": "isReduceOnly", "type": "bool"},
    {"name": "timeInForce", "type": "uint8"}, {"name": "selfTradePrevention", "type": "uint8"},
    {"name": "isLiquidationAcquisitionOnly", "type": "bool"},
    {"name": "delegatedPublicKey", "type": "address"}, {"name": "clientOrderId", "type": "string"}]


def order_td(wallet: str, nonce: str, market: str, side: str, quantity: str, reduce_only: bool,
             delegate: str) -> dict:
    """A market order (type 0), as the SDK signs it."""
    z = "0.00000000"
    return _td("Order", ORDER_FIELDS, {
        "nonce": nonce_int(nonce), "wallet": wallet, "marketSymbol": market, "orderType": 0,
        "orderSide": 0 if side == "buy" else 1, "quantity": quantity, "limitPrice": z,
        "triggerPrice": z, "triggerType": 0, "callbackRate": z, "conditionalOrderId": 0,
        "isReduceOnly": reduce_only, "timeInForce": 0, "selfTradePrevention": 0,
        "isLiquidationAcquisitionOnly": False, "delegatedPublicKey": delegate, "clientOrderId": ""})


_DOMAIN_FIELDS = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                  {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}]


def _full(td: dict) -> dict:
    msg = dict(td["message"])
    for f in td["types"][td["primaryType"]]:
        if f["type"].startswith("uint") and isinstance(msg.get(f["name"]), str):
            msg[f["name"]] = int(msg[f["name"]])
    return {**td, "message": msg, "types": {"EIP712Domain": _DOMAIN_FIELDS, **td["types"]}}


def recover(td: dict, sig: str) -> str:
    return Account.recover_message(encode_typed_data(full_message=_full(td)), signature=sig)


class SessionKey:
    def __init__(self, key_hex: str):
        self.acct = Account.from_key(key_hex)

    @staticmethod
    def new() -> tuple["SessionKey", str]:
        a = Account.create()
        return SessionKey(a.key.hex()), a.key.hex()

    @property
    def address(self) -> str:
        return self.acct.address

    def sign(self, td: dict) -> str:
        return "0x" + self.acct.sign_message(encode_typed_data(full_message=_full(td))).signature.hex().removeprefix("0x")


def deposit_calls(owner: str, units: int) -> list[dict]:
    """Relay destination calls on Katana: approve the Exchange, deposit for `owner`."""
    w = lambda x: hex(x)[2:].rjust(64, "0")
    a = lambda x: x.lower().removeprefix("0x").rjust(64, "0")
    return [{"to": VBUSDC, "value": "0", "data": "0x095ea7b3" + a(EXCHANGE) + w(units)},
            {"to": EXCHANGE, "value": "0", "data": DEPOSIT_SEL + w(units) + a(owner)}]


# ---- market data --------------------------------------------------------
class KatanaMarket(MarketSource):
    id = "katana"
    has = {"fetchOHLCV": True}

    def __init__(self, _cfg: dict | None = None):
        super().__init__()
        self.http = httpx.AsyncClient(timeout=10, headers=UA)
        self.by_symbol: dict[str, dict] = {}       # "ETH-USD" -> market
        self._snap: tuple[float, list] = (0.0, [])

    @staticmethod
    def _sym(m: dict) -> str:
        return f"{m['baseAsset']}/USD:USDC"

    async def _markets(self, max_age_s: float = 5.0) -> list[dict]:
        at, ms = self._snap
        if time.time() - at > max_age_s or not ms:
            ms = await get(self.http, "/v1/markets")
            self._snap = (time.time(), ms)
            for m in ms:
                self.by_symbol[m["market"]] = m
        return ms

    async def load_markets(self, reload: bool = False) -> dict:
        self.markets = {}
        for m in await self._markets(0):
            if m.get("type") != "perpetual":
                continue
            self.markets[self._sym(m)] = {
                "id": m["market"], "symbol": self._sym(m), "base": m["baseAsset"], "quote": "USD",
                "settle": "USDC", "swap": True, "active": m.get("status") == "active",
                "limits": {"leverage": {"max": round(1 / float(m["initialMarginFraction"]), 2)},
                           "amount": {"min": float(m["takerOrderMinimum"])}},
                "precision": {"amount": float(m["stepSize"]), "price": float(m["tickSize"])},
                "info": {"name": m["market"], "tradfi": False, "dayNtlVlm": m.get("volume24h")},
            }
        return self.markets

    def market_of(self, symbol: str) -> dict:
        return self.by_symbol[self.markets[symbol]["id"]]

    async def fetch_funding_rates(self, symbols=None) -> dict:
        return {self._sym(m): {"symbol": self._sym(m), "fundingRate": float(m.get("currentFundingRate") or 0),
                               "interval": "8h", "markPrice": float(m.get("indexPrice") or 0) or None, "info": {}}
                for m in await self._markets() if self._sym(m) in self.markets}

    async def fetch_tickers(self, symbols=None) -> dict:
        out = {}
        for m in await self._markets():
            sym = self._sym(m)
            if sym in self.markets:
                px = float(m.get("indexPrice") or 0) or None
                out[sym] = {"symbol": sym, "last": px, "close": px,
                            "quoteVolume": float(m.get("volume24h") or 0),
                            "percentage": float(m.get("indexPricePercentChange") or 0) * 100}
        return out

    async def fetch_order_book(self, symbol: str, limit: int = 50) -> dict:
        b = await get(self.http, "/v1/orderbook", {"market": self.markets[symbol]["id"], "level": 2,
                                                   "limit": max(1, min(int(limit or 50), 500))})
        return {"bids": [[float(p), float(q)] for p, q, *_ in b.get("bids") or []],
                "asks": [[float(p), float(q)] for p, q, *_ in b.get("asks") or []],
                "timestamp": int(time.time() * 1000)}

    async def fetch_ohlcv(self, symbol: str, timeframe: str = "1h", since: int | None = None,
                          limit: int | None = None) -> list[list]:
        from .sources import TF_S, weekly
        step = TF_S[timeframe]
        n = min(limit or 1000, 1000 if timeframe != "1w" else 140)
        if timeframe == "1w":
            n = min(n * 7, 1000)
        params = {"market": self.markets[symbol]["id"], "interval": TF[timeframe], "limit": n}
        if since:
            params["start"] = since
        rows = sorted([c["start"], float(c["open"]), float(c["high"]), float(c["low"]),
                       float(c["close"]), float(c.get("baseVolume") or 0)]
                      for c in await get(self.http, "/v1/candles", params))
        return weekly(rows) if timeframe == "1w" else rows

    async def live_stats(self, vm) -> dict:
        m = self.by_symbol.get(vm.native)
        if not m:
            return {}
        return {"mark": float(m.get("indexPrice") or 0) or None, "index": float(m.get("indexPrice") or 0) or None,
                "oi_base": float(m.get("openInterest") or 0), "next_funding_ms": m.get("nextFundingTime")}

    async def close(self) -> None:
        await self.http.aclose()
