"""RISEx (fully on-chain order book on RISE Chain) venue facts, market data and
request signing.

Docs: https://developer.rise.trade (REST, permits) and docs.risechain.com.
Verified against mainnet 2026-12-01:

  chain        RISE Chain (4153, OP Stack L2), collateral USDC.e (LayerZero
               mint/burn bridge from Arbitrum / Base / Ethereum)
  markets      GET /v1/markets: ~65 perps (crypto, US equities, commodities),
               hourly funding, integer size steps and price ticks
  access       gated mainnet: GET /v1/invite/check/{address} -> has_access.
               An invite code is a referral slug, redeemed by the wallet's
               personal_sign of a fixed sentence (www.rise.trade/api/invite-verify,
               what rise.trade itself calls)
  signer       a hot key registered on-chain against the account: the wallet
               signs EIP-712 RegisterSigner once, the key signs VerifySigner.
               The key signs a VerifyWitness permit per action (order, leverage).
               It can trade; it cannot withdraw (withdrawals are a Permit2-style
               transfer signed by the wallet itself)
  deposit      per-user deposit address on Arbitrum (www.rise.trade/api/bridge/
               address, dappId 1 = straight into the exchange account): one USDC
               transfer, credited in ~3-5 min. RISEx's minimum is $20: smaller
               transfers wait until the address has received $20 in total
  withdraw     the wallet signs PermitWitnessTransferFrom on RISE's
               CollateralManager; RISEx's backend pulls the USDC from the
               exchange account and bridges it to Arbitrum (LayerZero). Gasless
               for the user; $1 protocol fee (GlobalWithdraw.quote), minutes.
"""

import base64
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal

import httpx
from eth_abi import encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

from ..config import settings
from .sources import MarketSource, window

CHAIN_ID = 4153
USDC = "0xe436820ba0c69702c1d3e601d421c0ef38262739"       # USDC.e on RISE (6 dp)
GLOBAL_WITHDRAW = "0xE5E6268977575ccFcB50055c17a4563b8b0Ce24E"   # RISE -> other chains
ARB_EID, RISE_EID = 30110, 30401                          # LayerZero endpoint ids
EXCHANGE_DAPP = 1                                        # deposit address credits RISEx
MIN_DEPOSIT = 20.0
WITHDRAW_FEE = 1.0                                       # GlobalWithdraw.quote protocolFee
SIGNER_DAYS = 180
INVITE_MESSAGE = ("This signature verifies that I own the associated account and intend on "
                  "redeeming referral link {code} to access RISEx")
WAD = Decimal(10) ** 18
UA = {"User-Agent": "Mozilla/5.0 (anyliquid)", "Content-Type": "application/json"}


class RisexHTTPError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


def _err(r: httpx.Response) -> RisexHTTPError:
    try:
        e = r.json().get("error") or {}
        return RisexHTTPError(r.status_code, str(e.get("code") or ""), str(e.get("message") or e)[:300])
    except Exception:
        return RisexHTTPError(r.status_code, "", r.text[:300])


async def get(http: httpx.AsyncClient, path: str, params: dict | None = None) -> dict:
    r = await http.get(f"{settings.risex_api}{path}", params=params, headers=UA)
    if r.status_code >= 400:
        raise _err(r)
    return r.json().get("data") or {}


async def post(http: httpx.AsyncClient, path: str, body: dict, base: str | None = None) -> dict:
    r = await http.post(f"{base or settings.risex_api}{path}", json=body, headers=UA)
    if r.status_code >= 400:
        raise _err(r)
    d = r.json()
    return d.get("data", d) if isinstance(d, dict) else d


def wad(x) -> float:
    """API amounts come either as plain decimals or as 18-dp integers."""
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def from_wad(x) -> float:
    try:
        return float(Decimal(str(x)) / WAD)
    except Exception:
        return 0.0


# ---- sizes, prices, order packing ------------------------------------------
def floor_steps(m: dict, qty: float) -> int:
    return int((Decimal(str(qty)) / Decimal(m["config"]["step_size"])).to_integral_value(ROUND_DOWN))


def price_ticks(m: dict, price: float, side: str) -> int:
    """Protective price -> ticks, rounded toward the book (buy down, sell up)."""
    n = Decimal(str(price)) / Decimal(m["config"]["step_price"])
    return int(n.to_integral_value(ROUND_DOWN if side == "buy" else ROUND_UP))


def pack_order(market_id: int, size_steps: int, ticks: int, sell: bool, reduce_only: bool,
               order_type: int = 1, tif: int = 3, post_only: bool = False, stp: int = 0) -> int:
    """uint88 orderData: marketId | sizeSteps | priceTicks | flags | version=1."""
    if not 0 < size_steps < 2 ** 32 or not 0 <= ticks < 2 ** 24:
        raise ValueError(f"size {size_steps} / price {ticks} out of range")
    flags = (int(sell) | int(post_only) << 1 | int(reduce_only) << 2 | (stp & 3) << 3
             | (order_type & 1) << 5 | (tif & 3) << 6)
    return market_id << 70 | size_steps << 38 | ticks << 14 | flags << 6 | 1 << 1


def place_hash(order_data: int, client_order_id: int = 0) -> bytes:
    """Action hash for POST /v1/orders/place (no builder, no TTL)."""
    header = 0x01 | (0x04 if client_order_id else 0)
    return keccak(encode(["bytes32", "uint8", "uint88", "uint16", "uint64", "uint16"],
                         [keccak(text="RISE_PERPS_PLACE_ORDER_V1"), header, order_data, 0,
                          client_order_id, 0]))


def leverage_hash(market_id: int, leverage: int) -> bytes:
    return keccak(encode(["bytes32", "uint16", "uint8"],
                         [keccak(text="RISE_PERPS_UPDATE_LEVERAGE_V1"), market_id, leverage]))


# ---- EIP-712 ----------------------------------------------------------------
_DOMAIN_FIELDS = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                  {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}]


def full(td: dict) -> dict:
    """Browser typed data (viem shape) -> eth_account full message."""
    return {**td, "types": {"EIP712Domain": _DOMAIN_FIELDS, **td["types"]}}


def recover(td: dict, sig: str) -> str:
    return Account.recover_message(encode_typed_data(full_message=full(td)), signature=sig)


def register_signer_td(domain: dict, account: str, signer: str, message: str, expiration: int,
                       anchor: int, bit: int) -> dict:
    """What the wallet signs once to authorise the trading key."""
    return {"domain": domain, "primaryType": "RegisterSigner",
            "types": {"RegisterSigner": [
                {"name": "account", "type": "address"}, {"name": "signer", "type": "address"},
                {"name": "message", "type": "string"}, {"name": "expiration", "type": "uint32"},
                {"name": "nonceAnchor", "type": "uint48"}, {"name": "nonceBitmap", "type": "uint8"}]},
            "message": {"account": account, "signer": signer, "message": message,
                        "expiration": expiration, "nonceAnchor": anchor, "nonceBitmap": bit}}


def verify_signer_td(domain: dict, account: str, anchor: int, bit: int) -> dict:
    return {"domain": domain, "primaryType": "VerifySigner",
            "types": {"VerifySigner": [
                {"name": "account", "type": "address"}, {"name": "nonceAnchor", "type": "uint48"},
                {"name": "nonceBitmap", "type": "uint8"}]},
            "message": {"account": account, "nonceAnchor": anchor, "nonceBitmap": bit}}


def witness_td(domain: dict, account: str, router: str, action_hash: bytes, anchor: int,
               bit: int, deadline: int) -> dict:
    return {"domain": domain, "primaryType": "VerifyWitness",
            "types": {"VerifyWitness": [
                {"name": "account", "type": "address"}, {"name": "target", "type": "address"},
                {"name": "hash", "type": "bytes32"}, {"name": "nonceAnchor", "type": "uint48"},
                {"name": "nonceBitmap", "type": "uint8"}, {"name": "deadline", "type": "uint32"}]},
            "message": {"account": account, "target": router, "hash": action_hash,
                        "nonceAnchor": anchor, "nonceBitmap": bit, "deadline": deadline}}


def withdraw_td(domain: dict, account: str, amount_units: int, fee_units: int, nonce: int,
                deadline: int, receiver: str, dst_eid: int = ARB_EID) -> dict:
    """CollateralManager Permit2-style transfer the wallet signs to withdraw:
    RISEx's GlobalWithdraw pulls `amount` and bridges amount - fee to `receiver`."""
    return {"domain": domain, "primaryType": "PermitWitnessTransferFrom",
            "types": {
                "TokenPermissions": [{"name": "token", "type": "address"},
                                     {"name": "amount", "type": "uint256"}],
                "PermitWitnessTransferFrom": [
                    {"name": "permitted", "type": "TokenPermissions"},
                    {"name": "spender", "type": "address"}, {"name": "nonce", "type": "uint256"},
                    {"name": "deadline", "type": "uint256"},
                    {"name": "witness", "type": "WithdrawalWitness"}],
                "WithdrawalWitness": [
                    {"name": "dstAddress", "type": "address"}, {"name": "dstEid", "type": "uint32"},
                    {"name": "feeAmount", "type": "uint256"}, {"name": "netAmount", "type": "uint256"},
                    {"name": "srcAddress", "type": "address"}, {"name": "verifier", "type": "address"}]},
            "message": {"permitted": {"token": USDC, "amount": amount_units},
                        "spender": GLOBAL_WITHDRAW, "nonce": nonce, "deadline": deadline,
                        "witness": {"dstAddress": receiver, "dstEid": dst_eid, "feeAmount": fee_units,
                                    "netAmount": amount_units - fee_units, "srcAddress": account,
                                    "verifier": domain["verifyingContract"]}}}


# ---- TP/SL (developer.rise.trade: Place TP/SL order, Approve PermitSingle) ------
# uint8 codes in the signed data. The docs give the names only; these follow the
# order the API lists them in, which matches the documented order flags (side
# 1=Sell, orderType 0=Market). Fails safe: the body carries the names and RISEx
# rebuilds the signed data from them, so a wrong code is a rejected signature,
# never a different order.
SIDE = {"BUY": 0, "SELL": 1}
STOP_TYPE = {"TAKE_PROFIT": 0, "STOP_LOSS": 1}
ORDER_TYPE = {"MARKET": 0, "LIMIT": 1}
STOP_PRICE_OPTION = {"LAST_TRADED_PRICE": 0, "MARK_PRICE": 1}
TIF = {"GTC": 0, "GTT": 1, "FOK": 2, "IOC": 3}
TPSL_BUDGET_USD = 1_000_000          # notional RISEx's executor may fill for TP/SL
TPSL_ALLOWANCE_DAYS = 180


def place_tpsl_td(domain: dict, b: dict) -> dict:
    """PlaceTpslOrder, signed by the trading key, from the request body `b`."""
    return {"domain": domain, "primaryType": "PlaceTpslOrder",
            "types": {"PlaceTpslOrder": [
                {"name": "account", "type": "address"}, {"name": "marketId", "type": "uint64"},
                {"name": "side", "type": "uint8"}, {"name": "size", "type": "string"},
                {"name": "stopType", "type": "uint8"}, {"name": "stopPrice", "type": "string"},
                {"name": "limitPrice", "type": "string"}, {"name": "orderType", "type": "uint8"},
                {"name": "stopPriceOption", "type": "uint8"}, {"name": "tif", "type": "uint8"},
                {"name": "deadline", "type": "uint32"}, {"name": "sizePercentBps", "type": "uint32"}]},
            "message": {"account": b["account"], "marketId": int(b["market_id"]), "side": SIDE[b["side"]],
                        "size": b["size"], "stopType": STOP_TYPE[b["stop_type"]],
                        "stopPrice": b["stop_price"], "limitPrice": b["limit_price"],
                        "orderType": ORDER_TYPE[b["order_type"]],
                        "stopPriceOption": STOP_PRICE_OPTION[b["stop_price_option"]],
                        "tif": TIF[b["tif"]], "deadline": b["deadline"],
                        "sizePercentBps": b["size_percent_bps"]}}


def cancel_all_tpsl_td(domain: dict, account: str, market_id: int, deadline: int) -> dict:
    return {"domain": domain, "primaryType": "CancelAllTpslOrders",
            "types": {"CancelAllTpslOrders": [
                {"name": "account", "type": "address"}, {"name": "marketId", "type": "uint64"},
                {"name": "deadline", "type": "uint32"}]},
            "message": {"account": account, "marketId": market_id, "deadline": deadline}}


def permit_single_td(domain: dict, account: str, operator: str, budget_wad: int, expiry: int,
                     anchor: int, bit: int) -> dict:
    """What the WALLET signs once: RISEx's executor (OperatorHub) may fill up to
    `budget` of TP/SL orders for this account until `expiry`."""
    return {"domain": domain, "primaryType": "PermitSingle",
            "types": {"PermitSingle": [
                {"name": "account", "type": "address"}, {"name": "operator", "type": "address"},
                {"name": "budget", "type": "uint96"}, {"name": "allowanceExpiry", "type": "uint32"},
                {"name": "nonceAnchor", "type": "uint48"}, {"name": "nonceBitmap", "type": "uint8"}]},
            "message": {"account": account, "operator": operator, "budget": budget_wad,
                        "allowanceExpiry": expiry, "nonceAnchor": anchor, "nonceBitmap": bit}}


def compact_b64(sig) -> str:
    """eth_account signature -> EIP-2098 compact, base64 (permit.signature)."""
    r, s = sig.r.to_bytes(32, "big"), sig.s.to_bytes(32, "big")
    if sig.v == 28:
        s = bytes([s[0] | 0x80]) + s[1:]
    return base64.b64encode(r + s).decode()


def hex_to_b64(sig_hex: str) -> str:
    return base64.b64encode(bytes.fromhex(sig_hex.removeprefix("0x"))).decode()


class Signer:
    """The registered trading key (secp256k1)."""

    def __init__(self, key_hex: str):
        self.acct = Account.from_key(key_hex)

    @staticmethod
    def new() -> tuple["Signer", str]:
        a = Account.create()
        return Signer(a.key.hex()), a.key.hex()

    @property
    def address(self) -> str:
        return self.acct.address

    def sign(self, td: dict):
        return self.acct.sign_message(encode_typed_data(full_message=full(td)))


# ---- market data --------------------------------------------------------
def base_of(m: dict) -> str:
    return str(m.get("display_name") or m["config"]["name"]).split("/")[0].strip()


class RisexMarket(MarketSource):
    """RISEx market data in the shape MarketHub reads (see sources.py)."""
    id = "risex"

    def __init__(self, _cfg: dict | None = None):
        super().__init__()
        self.http = httpx.AsyncClient(timeout=10, headers=UA)
        self.by_id: dict[int, dict] = {}
        self._snap: tuple[float, list] = (0.0, [])

    @staticmethod
    def _sym(m: dict) -> str:
        return f"{base_of(m)}/USD:USDC"

    @staticmethod
    def _live(m: dict) -> bool:
        name = str(m.get("display_name") or "")
        return bool(m.get("active")) and "deprecated" not in name and m["config"].get("unlocked", True)

    async def _markets(self, max_age_s: float = 3.0) -> list[dict]:
        at, ms = self._snap
        if time.time() - at > max_age_s or not ms:
            r = await self.http.get(f"{settings.risex_api}/v1/markets")
            ms = r.raise_for_status().json()["data"]["markets"]
            self._snap = (time.time(), ms)
            for m in ms:
                if int(m["market_id"]) in self.by_id:
                    self.by_id[int(m["market_id"])] = m
        return ms

    async def load_markets(self, reload: bool = False) -> dict:
        self.markets = {}
        # one market per base: a relisted symbol keeps its newest live id
        for m in sorted(await self._markets(0), key=lambda m: int(m["market_id"])):
            if not self._live(m):
                continue
            c = m["config"]
            self.by_id[int(m["market_id"])] = m
            self.markets[self._sym(m)] = {
                "id": str(m["market_id"]), "symbol": self._sym(m), "base": base_of(m),
                "quote": "USD", "settle": "USDC", "swap": True,
                "active": not m.get("reduce_only") and not m.get("post_only"),
                "limits": {"leverage": {"max": float(c.get("max_leverage") or 1)},
                           "amount": {"min": max(float(c["step_size"]), float(c.get("min_order_size") or 0))}},
                "precision": {"amount": float(c["step_size"]), "price": float(c["step_price"])},
                "info": {"name": str(m["market_id"]), "tradfi": m.get("category") != "crypto",
                         "dayNtlVlm": m.get("quote_volume_24h")},
            }
        return self.markets

    def market_of(self, symbol: str) -> dict:
        return self.by_id[int(self.markets[symbol]["id"])]

    async def fetch_funding_rates(self, symbols=None) -> dict:
        out = {}
        for m in await self._markets():
            sym = self._sym(m)
            if sym in self.markets and self.markets[sym]["id"] == str(m["market_id"]):
                out[sym] = {"symbol": sym, "fundingRate": wad(m.get("current_funding_rate")),
                            "interval": "1h", "markPrice": wad(m.get("mark_price")) or None, "info": {}}
        return out

    async def fetch_tickers(self, symbols=None) -> dict:
        out = {}
        for m in await self._markets():
            sym = self._sym(m)
            if sym not in self.markets or self.markets[sym]["id"] != str(m["market_id"]):
                continue
            last = wad(m.get("mark_price")) or wad(m.get("last_price")) or None
            ch, lp = wad(m.get("change_24h")), wad(m.get("last_price"))
            out[sym] = {"symbol": sym, "last": last, "close": last,
                        "quoteVolume": wad(m.get("quote_volume_24h")),
                        "percentage": ch / (lp - ch) * 100 if lp and lp != ch else None}
        return out

    async def fetch_order_book(self, symbol: str, limit: int = 50) -> dict:
        m = self.market_of(symbol)
        r = await self.http.get(f"{settings.risex_api}/v1/orderbook",
                                params={"market_id": m["market_id"], "limit": max(1, min(int(limit or 50), 250))})
        b = r.raise_for_status().json()["data"]
        return {"bids": [[wad(x["price"]), wad(x["quantity"])] for x in b.get("bids") or []],
                "asks": [[wad(x["price"]), wad(x["quantity"])] for x in b.get("asks") or []],
                "timestamp": int(time.time() * 1000)}

    has = {"fetchOHLCV": True}

    async def fetch_ohlcv(self, symbol: str, timeframe: str = "1h", since: int | None = None,
                          limit: int | None = None) -> list[list]:
        step, start, end = window(timeframe, since, limit, 5000)
        m = self.market_of(symbol)
        r = await self.http.get(f"{settings.risex_api}/v1/markets/id/{m['market_id']}/trading-view-data",
                                params={"interval": step * 10 ** 9, "from": start * 10 ** 6,
                                        "to": end * 10 ** 6})
        rows = [[int(c["time"]) // 10 ** 6, wad(c["open"]), wad(c["high"]), wad(c["low"]),
                 wad(c["close"]), wad(c.get("volume"))]
                for c in (r.raise_for_status().json().get("data") or {}).get("data") or []]
        # RISEx opens each bar at the previous close, which can sit just outside
        # the bar's traded high/low: widen them so every bar is well formed
        return sorted([t, o, max(h, o, c), min(lo, o, c), c, v] for t, o, h, lo, c, v in rows)

    async def live_stats(self, vm) -> dict:
        m = next((x for x in await self._markets() if str(x["market_id"]) == vm.native), None)
        if not m:
            return {}
        return {"mark": wad(m.get("mark_price")) or None, "index": wad(m.get("index_price")) or None,
                "oi_base": wad(m.get("open_interest")),
                "next_funding_ms": int(m.get("next_funding_time") or 0) // 10 ** 6 or None}

    async def close(self) -> None:
        await self.http.aclose()
