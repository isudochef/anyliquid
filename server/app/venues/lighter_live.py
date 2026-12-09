"""Lighter live adapter.

Signing uses the official lighter-sdk, which ships its own version-matched Go
signer. The scanner moved off ccxt for Lighter for this reason: ccxt's ctypes
bindings garble account/api-key indices on linux-amd64 (see
funding-rate-arbitrage/scanner/lighter_exec.py).

Account lifecycle (measured 2026-11-15):
  1. No account until the first deposit. Relay cannot target an L1 address on
     Lighter, so the first deposit goes to Lighter's per-user intent address
     (POST /api/v1/createIntentAddress), which creates the account for the
     sender's L1 address. That takes minutes.
  2. Once the account exists: register an API key. The Go signer builds the
     ChangePubKey tx and a `messageToSign`. The USER's wallet personal_signs
     that message in the browser, and we attach it as L1Sig. The server never
     sees the wallet key.
  3. Later deposits use Relay straight to the account index: seconds, ~0.01%.
The API key trades, and can only "secure-withdraw" to the owner's own L1
address, so it gets the same encrypted-at-rest treatment as the HL agent key.
"""

import asyncio
import ctypes
import json
import time

import httpx
import lighter
from lighter.signer_client import decode_and_free

from ..config import settings
from .base import AccountState, Fill, Position, epoch_s

AGGRESSIVE = 0.01      # market order price bound vs mid (scanner value)
TPSL_SLIPPAGE = 0.10   # TP/SL market trigger: worst fill vs trigger price
TAKER_FEE_EST = 0.0    # Lighter's standard accounts trade fee-free
FILL_POLLS, FILL_POLL_S = 15, 0.6


async def _get(path: str, **params):
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{settings.lighter_api}/api/v1/{path}", params=params)
        return r.json()


async def find_account_index(l1_address: str) -> int | None:
    d = await _get("accountsByL1Address", l1_address=l1_address)
    subs = d.get("sub_accounts") or []
    return min(int(s["index"]) for s in subs) if subs else None   # master = lowest


async def create_intent_address(l1_address: str, amount_usd: float) -> str:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{settings.lighter_api}/api/v1/createIntentAddress",
                         data={"chain_id": "42161", "from_addr": l1_address,
                               "amount": str(int(amount_usd * 1e6))})
    d = r.json()
    if not d.get("intent_address"):
        raise RuntimeError(f"lighter createIntentAddress failed: {d}")
    return d["intent_address"]


async def account_state(account_index: int | None, hub) -> AccountState:
    if account_index is None:
        return AccountState("lighter", False)
    d = await _get("account", by="index", value=str(account_index))
    accts = d.get("accounts") or []
    if not accts:
        return AccountState("lighter", False)
    a = accts[0]
    positions = []
    for p in a.get("positions") or []:
        size = float(p.get("position") or 0)
        if not size:
            continue
        size = size if int(p.get("sign", 1)) == 1 else -size
        sym = p.get("symbol")
        imf = float(p.get("initial_margin_fraction") or 0)
        iso = int(p.get("margin_mode") or 0) == 1
        paid = p.get("total_funding_paid_out")
        positions.append(Position("lighter", sym, sym, size, float(p.get("avg_entry_price") or 0),
                                  hub.mark(sym, "lighter"),
                                  (100 / imf) if imf else None,
                                  float(p["liquidation_price"]) if p.get("liquidation_price") else None,
                                  margin=(float(p.get("allocated_margin") or 0) if iso
                                          else float(p.get("position_value") or 0) * imf / 100) or None,
                                  margin_mode="isolated" if iso else "cross",
                                  funding=-float(paid) if paid not in (None, "") else None))
    # total_asset_value includes isolated margin; `collateral` alone understates
    # (scanner lesson, lighter_exec.get_balance).
    equity = float(a.get("total_asset_value") or a.get("collateral") or 0)
    return AccountState("lighter", True, equity, float(a.get("available_balance") or 0), positions)


def build_api_key_registration(account_index: int) -> dict:
    """Step 1 of split signing: returns the message the user's wallet must sign,
    plus the pending tx and fresh API key (encrypt before persisting)."""
    priv, pub, err = lighter.create_api_key()
    if err:
        raise RuntimeError(f"create_api_key: {err}")
    idx = settings.lighter_api_key_index
    client = lighter.SignerClient(url=settings.lighter_api, account_index=account_index,
                                  api_private_keys={idx: priv})
    res = client.signer.SignChangePubKey(ctypes.c_char_p(pub.encode()),
                                         lighter.SignerClient.SKIP_NONCE_OFF,
                                         lighter.SignerClient.DEFAULT_NONCE, idx, account_index)
    err = decode_and_free(res.err)
    tx_info = decode_and_free(res.txInfo)
    decode_and_free(res.txHash)
    message = decode_and_free(res.messageToSign)
    if err:
        raise RuntimeError(f"SignChangePubKey: {err}")
    return {"api_key": priv, "api_key_index": idx, "tx_type": res.txType,
            "tx_info": tx_info, "message": message, "_client": client}


def check_relay_exit(body: dict, user: str, account_index: int, amount: float) -> dict:
    """Relay's Lighter-origin quote is one L2 `transfer` to Relay's account.
    Check it pays the user (on Arbitrum), moves USDC perps->perps, and is the
    amount we asked for, before the user is asked to sign anything."""
    rcpt = ((body.get("details") or {}).get("recipient") or "").lower()
    if rcpt != user.lower():
        raise ValueError(f"relay quote pays {rcpt or 'nobody'}, not the user")
    steps = body.get("steps") or []
    if len(steps) != 1 or len(steps[0].get("items") or []) != 1:
        raise ValueError("unexpected relay steps for a Lighter exit")
    a = steps[0]["items"][0]["data"]["action"]
    p = a["parameters"]
    if a["type"] != "transfer" or int(p["assetIndex"]) != lighter.SignerClient.ASSET_ID_USDC \
            or int(p["fromRouteType"]) != 0 or int(p["toRouteType"]) != 0 \
            or abs(int(p["amount"]) - int(round(amount * 1e6))) > 1 \
            or int(p["toAccountIndex"]) == account_index or int(p["usdcFee"]) > 2_000_000:
        raise ValueError(f"unexpected relay transfer: {a}")
    return p


async def build_transfer(trader: "LighterTrader", p: dict) -> dict:
    """Split signing again: the API key signs the Transfer, the user's wallet
    personal_signs messageToSign (L1Sig). Takes the key's next nonce under the
    SDK's per-key lock so it cannot collide with an order."""
    signer, idx = trader.signer, trader.idx
    async with signer.nonce_manager.lock(idx):
        _, nonce = await signer.nonce_manager.async_next_nonce(idx)
        res = signer.signer.SignTransfer(int(p["toAccountIndex"]), int(p["assetIndex"]),
                                         int(p["fromRouteType"]), int(p["toRouteType"]),
                                         int(p["amount"]), int(p["usdcFee"]),
                                         ctypes.c_char_p(str(p["memo"]).encode()),
                                         lighter.SignerClient.SKIP_NONCE_OFF, nonce, idx,
                                         trader.account_index)
    err = decode_and_free(res.err)
    tx_info = decode_and_free(res.txInfo)
    decode_and_free(res.txHash)
    message = decode_and_free(res.messageToSign)
    if err:
        signer.nonce_manager.acknowledge_failure(idx)
        raise RuntimeError(f"SignTransfer: {err}")
    return {"tx_type": res.txType, "tx_info": tx_info, "message": message}


async def submit_api_key_registration(pending: dict, l1_signature: str) -> None:
    client: lighter.SignerClient = pending["_client"]
    info = json.loads(pending["tx_info"])
    info["L1Sig"] = l1_signature if l1_signature.startswith("0x") else "0x" + l1_signature
    try:
        resp = await client.send_tx(tx_type=pending["tx_type"], tx_info=json.dumps(info))
        if getattr(resp, "code", 200) not in (200, 0):
            raise RuntimeError(f"lighter ChangePubKey rejected: {resp}")
        for _ in range(20):               # key becomes usable after the next block
            await asyncio.sleep(1.5)
            if client.check_client() is None:
                return
        raise RuntimeError("lighter API key not active after 30s")
    finally:
        await client.close()


class LighterTrader:
    """Per-user port of scanner/lighter_exec.LighterLiveExecutor.place_market."""

    def __init__(self, hub, account_index: int, api_key: str, api_key_index: int):
        self.hub = hub
        self.account_index, self.idx = account_index, api_key_index
        self.signer = lighter.SignerClient(url=settings.lighter_api, account_index=account_index,
                                           api_private_keys={api_key_index: api_key})
        self._coi = int(time.time() * 1000) % (2 ** 31)

    async def close(self):
        await self.signer.close()

    def _market(self, asset: str) -> dict:
        vm = self.hub.market(asset, "lighter")
        m = self.hub.ex["lighter"].market(vm.symbol)
        info = m["info"]
        return {"id": int(info["market_id"]), "size_dec": int(info["supported_size_decimals"]),
                "price_dec": int(info["supported_price_decimals"]),
                "min_base": float(info.get("min_base_amount") or 0), "symbol": vm.symbol}

    async def _position_qty(self, market_id: int) -> float:
        d = await _get("account", by="index", value=str(self.account_index))
        for p in (d.get("accounts") or [{}])[0].get("positions") or []:
            if int(p["market_id"]) == market_id:
                size = float(p.get("position") or 0)
                return size if int(p.get("sign", 1)) == 1 else -size
        return 0.0

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool) -> Fill:
        try:
            m = self._market(asset)
            if qty < m["min_base"]:
                return Fill(False, error=f"size below Lighter minimum {m['min_base']}")
            if not reduce_only:
                _, _, err = await self.signer.update_leverage(
                    m["id"], lighter.SignerClient.CROSS_MARGIN_MODE, int(leverage),
                    api_key_index=self.idx)
                if err:
                    return Fill(False, error=f"update_leverage: {err}")
            book = await self.hub.book("lighter", m["symbol"], 5)
            mid = (book["bids"][0][0] + book["asks"][0][0]) / 2
            bound = mid * (1 + AGGRESSIVE) if side == "buy" else mid * (1 - AGGRESSIVE)
            before = await self._position_qty(m["id"])
            self._coi = (self._coi + 1) % (2 ** 31)
            integ = {}
            if settings.lighter_integrator_account:
                fee = int(settings.lighter_integrator_fee_bps * 100)   # quote*fee/1e6 units
                integ = {"integrator_account_index": settings.lighter_integrator_account,
                         "integrator_taker_fee": fee, "integrator_maker_fee": fee}
            _tx, resp, err = await self.signer.create_market_order(
                market_index=m["id"], client_order_index=self._coi,
                base_amount=int(round(qty * 10 ** m["size_dec"])),
                avg_execution_price=int(round(bound * 10 ** m["price_dec"])),
                is_ask=side == "sell", reduce_only=reduce_only, api_key_index=self.idx, **integ)
            if err:
                return Fill(False, error=f"create_market_order: {err}")
            # trade feed indexes async: confirm by position delta (scanner pattern)
            filled = 0.0
            for _ in range(FILL_POLLS):
                await asyncio.sleep(FILL_POLL_S)
                filled = abs(await self._position_qty(m["id"]) - before)
                if filled > 0:
                    break
            bfee = filled * mid * settings.lighter_integrator_fee_bps / 1e4
            return Fill(filled > 0, filled, mid, 0.0, bfee, ref=str(self._coi),
                        error=None if filled else "fill not confirmed",
                        raw={"tx_hash": getattr(resp, "tx_hash", None)})
        except Exception as e:
            return Fill(False, error=f"{type(e).__name__}: {e}")

    async def fills_since(self, asset: str, since: float) -> list[dict]:
        """Fills on this market since `since` (unix s), for closes made outside the
        app (TP/SL, liquidation): [{side buy|sell, size, px, fee, ref, t}]."""
        m = self._market(asset)
        token, err = self.signer.create_auth_token_with_expiry(api_key_index=self.idx)
        if err:
            raise RuntimeError(f"auth token: {err}")
        res = await self.signer.order_api.trades(sort_by="timestamp", limit=100, authorization=token,
                                                 market_id=m["id"], account_index=self.account_index,
                                                 sort_dir="desc")
        out = []
        for t in res.trades or []:
            ts = epoch_s(t.timestamp)
            if ts < since:
                continue
            sold = int(t.ask_account_id) == self.account_index
            if not sold and int(t.bid_account_id) != self.account_index:
                continue
            size, px = float(t.size), float(t.price)
            out.append({"side": "sell" if sold else "buy", "size": size, "px": px,
                        "fee": size * px * TAKER_FEE_EST, "ref": str(t.ask_id if sold else t.bid_id), "t": ts})
        return out

    # ---- TP/SL (see app/tpsl.py) ------------------------------------------
    async def set_tpsl(self, asset: str, long: bool, qty: float, tp: float | None,
                       sl: float | None) -> dict:
        """Reduce-only TAKE_PROFIT / STOP_LOSS market orders on the mark price,
        sized to the whole position (`qty`). They expire after 28 days:
        tpsl.refresh re-places them."""
        m = self._market(asset)
        base = int(round(qty * 10 ** m["size_dec"]))
        if base <= 0:
            raise RuntimeError("no position size for TP/SL")
        refs: dict = {"market_id": m["id"], "coi": []}
        try:
            for kind, px in (("tp", tp), ("sl", sl)):
                if not px:
                    continue
                # worst fill once triggered: 10% past the trigger (Hyperliquid's tolerance)
                bound = px * (1 - TPSL_SLIPPAGE) if long else px * (1 + TPSL_SLIPPAGE)
                self._coi = (self._coi + 1) % (2 ** 31)
                fn = self.signer.create_tp_order if kind == "tp" else self.signer.create_sl_order
                _tx, _resp, err = await fn(m["id"], self._coi, base,
                                           int(round(px * 10 ** m["price_dec"])),
                                           int(round(bound * 10 ** m["price_dec"])),
                                           long, True, api_key_index=self.idx)   # is_ask=closing a long
                if err:
                    raise RuntimeError(f"{'take profit' if kind == 'tp' else 'stop loss'}: {err}")
                refs["coi"].append(self._coi)
        except Exception:
            if refs["coi"]:
                await self.clear_tpsl(asset, refs)
            raise
        return refs

    async def clear_tpsl(self, asset: str, refs: dict | None = None) -> None:
        """Cancel every reduce-only trigger order on this market (read from the
        account's active orders, so leftovers go too)."""
        m = self._market(asset)
        token, err = self.signer.create_auth_token_with_expiry(api_key_index=self.idx)
        if err:
            raise RuntimeError(f"auth token: {err}")
        res = await self.signer.order_api.account_active_orders(
            authorization=token, account_index=self.account_index, market_id=m["id"])
        for o in res.orders or []:
            if o.reduce_only and float(o.trigger_price or 0) > 0:
                _tx, _resp, err = await self.signer.cancel_order(m["id"], o.order_index,
                                                                 api_key_index=self.idx)
                if err:
                    raise RuntimeError(f"cancel {o.order_index}: {err}")


# ---- driver ------------------------------------------------------------------
from .. import cash  # noqa: E402
from .. import rails as _rails  # noqa: E402
from ..auth import decrypt, encrypt  # noqa: E402
from ..config import ARB_USDC  # noqa: E402
from ..db import db  # noqa: E402
from .driver import DepositFailed, FundCtx, VenueDriver  # noqa: E402


class LighterDriver(VenueDriver):
    """Two rails, picked by whether the Lighter account exists yet:
      first  : USDC transfer to Lighter's per-user intent address (creates the
               account for the sender's L1 address; minutes)
      repeat : Relay intent to the account index (seconds, ~0.01%)"""
    id = "lighter"

    async def _index(self, user) -> int | None:
        meta = self.va(user)["meta"]
        idx = meta.get("account_index")
        if idx is None:
            idx = await find_account_index(user["address"])
            if idx is not None:
                db.update_venue_account(user["id"], self.id, meta={**meta, "account_index": idx})
        return idx

    async def state(self, user):
        return await account_state(await self._index(user), self.hub)

    async def deposit(self, job, user, q, ctx: FundCtx):
        idx = await self._index(user)
        if q["rail"] == "relay" and idx is not None:
            await self.relay_deposit(job, user, q, ctx, recipient=str(idx))
            await self.wait_credit(user, ctx, timeout_s=180)
            return
        addr = await create_intent_address(user["address"], q["deposit"])
        ctx.note(intent_address=addr)
        txs = [{**_rails.erc20_transfer(ARB_USDC, addr, q["deposit"]),
                "label": "Send USDC to your Lighter deposit address"}]
        await self.send_usdc(job, user, q, txs, "Open your Lighter account", ctx)
        await self.wait_credit(user, ctx, timeout_s=1200)

    async def onboard(self, job, user):
        idx = await self._index(user)
        if idx is None:
            raise DepositFailed("Lighter account not found; it is created by the first deposit")
        pending = build_api_key_registration(idx)
        res = await job.ask({"kind": "sign", "requests": [{
            "id": "lighter_api_key", "kind": "message", "message": pending["message"],
            "label": "Allow trading on Lighter (cannot withdraw to other addresses)"}]})
        await submit_api_key_registration(pending, res["lighter_api_key"])
        db.update_venue_account(user["id"], self.id, status="ready",
                                agent_key_enc=encrypt(pending["api_key"]),
                                meta={**self.va(user)["meta"], "account_index": idx,
                                      "api_key_index": pending["api_key_index"]})
        self._traders.pop(user["id"], None)

    async def withdraw(self, job, user, amount, ctx: FundCtx):
        """Free USDC -> the user's Arbitrum wallet: a Lighter transfer to Relay's
        account (memo = Relay request id), Relay pays out on Arbitrum. Lighter
        charges its $1 transfer fee on top. The user signs one message."""
        idx = await self._index(user)
        if idx is None or not self.onboarded(user):
            raise DepositFailed("Lighter account not set up in this app")
        body = await _rails.relay_pull_quote(self.id, amount, user["address"], lighter_index=idx)
        p = check_relay_exit(body, user["address"], idx, amount)
        pending = await build_transfer(self.trader(user), p)
        res = await job.ask({"kind": "sign", "requests": [{
            "id": "lighter_transfer", "kind": "message", "message": pending["message"],
            "label": f"Move {amount:,.2f} USDC from Lighter to your wallet (via Relay)"}]})
        sig = res.get("lighter_transfer")
        if not sig:
            raise DepositFailed("missing signature for the Lighter transfer")
        info = json.loads(pending["tx_info"])
        info["L1Sig"] = sig if sig.startswith("0x") else "0x" + sig
        ctx.note(relay_request_id=body["requestId"], recipient=user["address"])
        resp = await self.trader(user).signer.send_tx(tx_type=pending["tx_type"], tx_info=json.dumps(info))
        if getattr(resp, "code", 200) not in (200, 0):
            raise DepositFailed(f"Lighter rejected the transfer: {resp}")
        ctx.sent()
        deadline = time.time() + 180
        while time.time() < deadline:
            await asyncio.sleep(2)
            s = await cash.relay_status(body["requestId"])
            if s == "success":
                break
            if s in ("refund", "failure"):
                cash.update_move(ctx.move_id, "refunded")
                raise DepositFailed("Relay could not fill the transfer and refunded it")
        await self.wait_cash(user, ctx, timeout_s=120)
        return f"${ctx.receive:,.2f} back in your cash"

    def _make_trader(self, user):
        va = self.va(user)
        return LighterTrader(self.hub, va["meta"]["account_index"], decrypt(va["agent_key_enc"]),
                             va["meta"]["api_key_index"])
