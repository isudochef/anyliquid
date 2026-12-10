"""Hyperliquid live adapter.

Split of responsibilities (brief section 3.1):
  * the USER's embedded wallet signs, once, in the browser: approveAgent,
    approveBuilderFee, and any withdraw3 (destination pinned to their own
    address). We only build the EIP-712 payloads and relay the signatures.
  * a per-user AGENT key held by the server signs orders. It cannot withdraw
    or transfer. Orders go through ccxt (same as the scanner's LiveExecutor),
    configured so ccxt attaches OUR builder code and does not run its default
    "approve ccxt's builder + set CCXT1 referral" initialisation.
"""

import asyncio
import logging
import time

import ccxt.async_support as ccxt
import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data

from ..config import settings
from .base import AccountState, Fill, Position

log = logging.getLogger(__name__)

UNIFIED = ("unifiedAccount", "portfolioMargin")   # one USDC balance backs every USDC dex
SIG_CHAIN_ID = "0xa4b1"          # Arbitrum: the chain the embedded wallet lives on
AGENT_NAME = "perps-aggregator"  # named agent: does not displace the HL web app's agent

_TYPES = {
    "approveAgent": ("HyperliquidTransaction:ApproveAgent", [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "agentAddress", "type": "address"},
        {"name": "agentName", "type": "string"},
        {"name": "nonce", "type": "uint64"}]),
    "approveBuilderFee": ("HyperliquidTransaction:ApproveBuilderFee", [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "maxFeeRate", "type": "string"},
        {"name": "builder", "type": "address"},
        {"name": "nonce", "type": "uint64"}]),
    "withdraw3": ("HyperliquidTransaction:Withdraw", [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "destination", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "time", "type": "uint64"}]),
}
_DOMAIN_TYPES = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                 {"name": "chainId", "type": "uint256"},
                 {"name": "verifyingContract", "type": "address"}]


def _typed(action: dict) -> dict:
    primary, fields = _TYPES[action["type"]]
    return {
        "domain": {"name": "HyperliquidSignTransaction", "version": "1",
                   "chainId": int(SIG_CHAIN_ID, 16),
                   "verifyingContract": "0x0000000000000000000000000000000000000000"},
        "types": {primary: fields},
        "primaryType": primary,
        "message": {f["name"]: action[f["name"]] for f in fields},
    }


def _action(kind: str, **fields) -> dict:
    return {"type": kind, "signatureChainId": SIG_CHAIN_ID,
            "hyperliquidChain": "Mainnet", **fields}


def onboarding_requests(agent_address: str) -> list[dict]:
    """Typed-data the user's wallet must sign, one entry per action."""
    nonce = int(time.time() * 1000)
    reqs = [_action("approveAgent", agentAddress=agent_address, agentName=AGENT_NAME,
                    nonce=nonce)]
    if settings.hl_builder_address:
        rate = f"{settings.hl_builder_fee_tenths_bp / 1000:g}%"   # 50 tenths-bp -> 0.05%
        reqs.append(_action("approveBuilderFee", maxFeeRate=rate,
                            builder=settings.hl_builder_address, nonce=nonce + 1))
    return [{"id": a["type"], "kind": "typed_data", "action": a, "typed_data": _typed(a),
             "label": {"approveAgent": "Allow trading on Hyperliquid (cannot withdraw)",
                       "approveBuilderFee": "Approve app fee on Hyperliquid"}[a["type"]]}
            for a in reqs]


def withdraw_request(user_address: str, amount: float) -> dict:
    a = _action("withdraw3", destination=user_address.lower(), amount=f"{amount:.2f}",
                time=int(time.time() * 1000))
    return {"id": "withdraw3", "kind": "typed_data", "action": a, "typed_data": _typed(a),
            "label": f"Withdraw {amount:.2f} USDC from Hyperliquid to your wallet"}


def relay_exit_requests(body: dict, user: str, amount: float) -> tuple[dict, dict]:
    """Turn a Relay HyperCore-origin quote into the two typed-data requests the
    user's wallet signs, after checking it really pays the user."""
    det = body.get("details") or {}
    rcpt = (det.get("recipient") or "").lower()
    if rcpt and rcpt != user.lower():
        raise ValueError(f"relay quote pays {rcpt}, not the user")
    steps = {s["id"]: s for s in body.get("steps", [])}
    auth = steps["authorize"]["items"][0]["data"]
    dep = steps["deposit"]["items"][0]["data"]
    sign = auth["sign"]
    auth_td = {"domain": sign["domain"], "types": sign["types"],
               "primaryType": sign["primaryType"], "message": sign["value"]}
    if (sign["value"].get("wallet") or "").lower() != user.lower():
        raise ValueError("relay authorization is for another wallet")
    params = dep["action"]["parameters"]
    if dep["action"]["type"] != "sendAsset" or not params["token"].startswith("USDC") \
            or abs(float(params["amount"]) - amount) > 0.011 or params.get("fromSubAccount"):
        raise ValueError(f"unexpected relay deposit action: {dep['action']}")
    primary = dep["eip712PrimaryType"]
    fields = dep["eip712Types"][primary]
    _TYPES.setdefault("sendAsset", (primary, fields))
    action = {"type": "sendAsset", "signatureChainId": SIG_CHAIN_ID, **params}
    return ({"id": "relay_authorize", "kind": "typed_data", "typed_data": auth_td,
             "post": auth["post"], "label": "Authorize the Relay transfer"},
            {"id": "sendAsset", "kind": "typed_data", "action": action, "typed_data": _typed(action),
             "label": f"Move {amount:,.2f} USDC from Hyperliquid to your wallet (via Relay)"})


def verify_signer(typed_data: dict, signature: str, expected: str) -> None:
    full = {**typed_data, "types": {**typed_data["types"], "EIP712Domain": _DOMAIN_TYPES}}
    got = Account.recover_message(encode_typed_data(full_message=full), signature=signature)
    if got.lower() != expected.lower():
        raise ValueError(f"signature is from {got}, expected {expected}")


async def submit_user_action(action: dict, signature: str) -> dict:
    sig = bytes.fromhex(signature.removeprefix("0x"))
    nonce = action.get("nonce") or action.get("time")
    payload = {"action": action, "nonce": nonce,
               "signature": {"r": "0x" + sig[:32].hex(), "s": "0x" + sig[32:64].hex(),
                             "v": sig[64] if sig[64] >= 27 else sig[64] + 27}}
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{settings.hl_api}/exchange", json=payload)
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text
    if r.status_code != 200 or not isinstance(body, dict) or body.get("status") != "ok":
        raise RuntimeError(f"hyperliquid rejected {action['type']}: {body}")
    return body


async def _info(payload: dict):
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{settings.hl_api}/info", json=payload)
        r.raise_for_status()
        return r.json()


async def account_state(address: str, hub) -> AccountState:
    """Scanner lesson (execution.py get_balance): in unified-account mode the USDC
    lives in spotClearinghouseState and perp accountValue is the SAME money, so
    summing both double-counts. Pick the right view per account mode."""
    perp, spot, mode = await asyncio.gather(
        _info({"type": "clearinghouseState", "user": address}),
        _info({"type": "spotClearinghouseState", "user": address}),
        _info({"type": "userAbstraction", "user": address}))
    ms = perp.get("marginSummary") or {}
    positions = []
    aps = list(perp.get("assetPositions") or [])
    if mode in UNIFIED:
        # HIP-3 positions live in each dex's own clearinghouse; the money is in spot.
        dexes = hub.hl_usdc_dexes()
        res = await asyncio.gather(*[_info({"type": "clearinghouseState", "user": address, "dex": d})
                                     for d in dexes], return_exceptions=True)
        for r in res:
            if isinstance(r, dict):
                aps += r.get("assetPositions") or []
    for ap in aps:
        p = ap.get("position") or {}
        coin, size = p.get("coin"), float(p.get("szi") or 0)
        if not size:
            continue
        key = hub.by_symbol.get(("hyperliquid", _ccxt_symbol(hub, coin)), coin)
        lev = (p.get("leverage") or {}).get("value")
        cum = (p.get("cumFunding") or {}).get("sinceOpen")   # HL: + means the user paid
        positions.append(Position("hyperliquid", key, coin, size, float(p.get("entryPx") or 0),
                                  hub.mark(key, "hyperliquid"),
                                  float(lev) if lev else None,
                                  float(p["liquidationPx"]) if p.get("liquidationPx") else None,
                                  margin=float(p.get("marginUsed") or 0) or None,
                                  margin_mode=(p.get("leverage") or {}).get("type"),
                                  funding=-float(cum) if cum is not None else None))
    usdc = next((b for b in spot.get("balances", []) if b.get("coin") == "USDC"), None)
    if mode in UNIFIED and usdc:
        total, hold = float(usdc.get("total") or 0), float(usdc.get("hold") or 0)
        equity = total + sum(p.upnl for p in positions)
        free = max(0.0, total - hold)
    else:
        equity = float(ms.get("accountValue") or 0)
        free = float(perp.get("withdrawable") or 0)
    exists = equity > 0 or bool(positions) or bool(usdc and float(usdc.get("total") or 0) > 0)
    return AccountState("hyperliquid", exists, equity, free, positions)


def _ccxt_symbol(hub, coin: str) -> str:
    for vm in (m for a in hub.assets.values() for m in a.markets.values()
               if m.venue == "hyperliquid"):
        if vm.native == coin:
            return vm.symbol
    return coin


class HyperliquidTrader:
    """Per-user ccxt client signing with the agent key."""

    def __init__(self, hub, user_address: str, agent_key: str, builder_approved: bool):
        src = hub.ex["hyperliquid"]
        opts = {"defaultType": "swap", "refSet": True,
                "defaultSlippage": settings.max_slippage,
                # ccxt only attaches a builder when approvedBuilderFee is True;
                # otherwise it would try to approve ccxt's builder with our agent key.
                "approvedBuilderFee": builder_approved and bool(settings.hl_builder_address),
                "builderFee": True,
                "builder": settings.hl_builder_address or None,
                "feeInt": settings.hl_builder_fee_tenths_bp}
        for k in src.options.get("marketHelperProps", []):   # HIP-3 lookup tables
            if k in src.options:
                opts[k] = src.options[k]
        self.ex = ccxt.hyperliquid({"walletAddress": user_address, "privateKey": agent_key,
                                    "options": opts, "enableRateLimit": True})
        self.ex.set_markets(src.markets, src.currencies)   # skip a 13 s load_markets per user
        self.hub = hub
        self.user = user_address
        self._unified = False

    async def ensure_unified(self) -> None:
        """HIP-3 dexes (xyz:NVDA, ...) margin from their own balance in standard
        mode, so the USDC we deposit would not count. Unified account mode makes
        the one USDC balance back every USDC-collateral dex. The agent key can
        set it (agentSetAbstraction): no user signature, cannot move funds."""
        if self._unified:
            return
        mode = await _info({"type": "userAbstraction", "user": self.user})
        if mode not in UNIFIED:
            res = await self.ex.set_agent_abstraction("u")
            if not isinstance(res, dict) or res.get("status") != "ok":
                raise RuntimeError(f"could not enable unified account: {res}")
            mode = await _info({"type": "userAbstraction", "user": self.user})
            if mode not in UNIFIED:
                raise RuntimeError(f"account mode is still {mode}")
        self._unified = True

    async def close(self):
        await self.ex.close()

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool) -> Fill:
        vm = self.hub.market(asset, "hyperliquid")
        try:
            if vm.hip3:
                await self.ensure_unified()
            if not reduce_only:
                await self.ex.set_leverage(int(leverage), vm.symbol,
                                           {"marginMode": "isolated" if vm.hip3 else "cross"})
            book = await self.hub.book("hyperliquid", vm.symbol, 5)
            mid = (book["bids"][0][0] + book["asks"][0][0]) / 2
            amount = float(self.ex.amount_to_precision(vm.symbol, qty))
            params = {"reduceOnly": True} if reduce_only else {}
            order = await self.ex.create_order(vm.symbol, "market", side, amount, mid, params)
            info = order.get("info") or {}
            filled = info.get("filled") or {}
            if info.get("error"):
                return Fill(False, error=str(info["error"]), raw=info)
            size = float(filled.get("totalSz") or order.get("filled") or 0)
            avg = float(filled.get("avgPx") or order.get("average") or mid)
            notional = size * avg
            bfee = notional * settings.hl_builder_fee_tenths_bp / 1e5 \
                if self.ex.options.get("approvedBuilderFee") else 0.0
            return Fill(size > 0, size, avg, notional * 4.5e-4, bfee,
                        ref=str(filled.get("oid") or order.get("id")),
                        error=None if size > 0 else "order did not fill (IOC)", raw=info)
        except (ccxt.BaseError, RuntimeError, httpx.HTTPError) as e:
            return Fill(False, error=f"{type(e).__name__}: {e}")

    async def fills_since(self, asset: str, since: float) -> list[dict]:
        """Fills on this market since `since` (unix s), for closes made outside the
        app (TP/SL, liquidation): [{side buy|sell, size, px, fee, ref, t}]."""
        vm = self.hub.market(asset, "hyperliquid")
        rows = await self.ex.fetch_my_trades(vm.symbol, int(since * 1000))
        return [{"side": t["side"], "size": float(t["amount"]), "px": float(t["price"]),
                 "fee": float((t.get("fee") or {}).get("cost") or 0), "ref": str(t.get("order") or t.get("id")),
                 "t": t["timestamp"] / 1000} for t in rows]

    # ---- TP/SL (see app/tpsl.py) ------------------------------------------
    async def set_tpsl(self, asset: str, long: bool, qty: float, tp: float | None,
                       sl: float | None) -> dict:
        """Position TP/SL (grouping positionTpsl, size 0): market triggers on the
        mark price that follow the position's size, so `qty` is not needed."""
        vm = self.hub.market(asset, "hyperliquid")
        if vm.hip3:
            await self.ensure_unified()
        params: dict = {"grouping": "positionTpsl"}
        if tp:
            params["takeProfit"] = {"triggerPrice": tp, "type": "market"}
        if sl:
            params["stopLoss"] = {"triggerPrice": sl, "type": "market"}
        # side = the POSITION's side: ccxt makes the trigger orders the opposite side
        orders = await self.ex.create_orders([{"symbol": vm.symbol, "type": "market",
                                               "side": "buy" if long else "sell", "amount": 0,
                                               "price": vm.mark, "params": params}])
        ids, errors = [], []
        for o in orders:
            info = o.get("info")
            err = info.get("error") if isinstance(info, dict) else None
            if err:
                errors.append(str(err))
            elif o.get("id"):
                ids.append(str(o["id"]))
        if errors:
            if ids or len(errors) < len(orders):
                await self.clear_tpsl(asset, {"oids": ids})      # half placed: take it back
            raise RuntimeError("; ".join(errors))
        # Hyperliquid answers a position TP/SL with "waitingForTrigger" and no order
        # id (the order is live). Read the ids back from the open orders.
        want = bool(tp) + bool(sl)
        if len(ids) < want:
            try:
                ids = [str(o["id"]) for o in await self._triggers(vm.symbol)]
            except ccxt.BaseError as e:
                log.warning("hyperliquid TP/SL ids for %s: %s", asset, e)
            if len(ids) < want:
                # accepted without an error; clear_tpsl finds them by listing, not by id
                log.warning("hyperliquid TP/SL for %s: %d of %d ids read back", asset, len(ids), want)
        return {"oids": ids}

    async def _triggers(self, symbol: str) -> list[dict]:
        """Open reduce-only trigger orders on this market (TP/SL)."""
        return [o for o in await self.ex.fetch_open_orders(symbol)
                if o.get("reduceOnly") or o.get("triggerPrice") or o.get("stopPrice")]

    async def clear_tpsl(self, asset: str, refs: dict | None = None) -> None:
        """Cancel every reduce-only trigger order on this market, not just ours
        by id: a leftover stop could otherwise close a future position."""
        vm = self.hub.market(asset, "hyperliquid")
        ids = {str(x) for x in (refs or {}).get("oids", [])}
        try:
            ids |= {str(o["id"]) for o in await self._triggers(vm.symbol)}
        except ccxt.BaseError as e:
            log.warning("hyperliquid open orders for %s: %s", asset, e)
        if ids:
            await self.ex.cancel_orders(sorted(ids), vm.symbol)


# ---- driver ------------------------------------------------------------------
from .. import cash, rails  # noqa: E402
from ..auth import decrypt, encrypt, new_agent_key  # noqa: E402
from ..db import db  # noqa: E402
from .driver import DepositFailed, FundCtx, VenueDriver  # noqa: E402


class HyperliquidDriver(VenueDriver):
    """Cash -> Relay intent (Arbitrum USDC -> HyperCore perps USDC, a solver
    fronts it: seconds, $0 relayer fee measured) -> agent-signed order."""
    id = "hyperliquid"

    async def state(self, user):
        return await account_state(user["address"], self.hub)

    async def deposit(self, job, user, q, ctx: FundCtx):
        await self.relay_deposit(job, user, q, ctx, recipient=user["address"])
        await self.wait_credit(user, ctx, timeout_s=120)

    async def onboard(self, job, user):
        agent_addr, agent_key = new_agent_key()
        reqs = onboarding_requests(agent_addr)
        res = await job.ask({"kind": "sign", "requests": [
            {k: r[k] for k in ("id", "kind", "typed_data", "label")} for r in reqs]})
        for r in reqs:
            sig = res.get(r["id"])
            if not sig:
                raise DepositFailed(f"missing signature for {r['id']}")
            verify_signer(r["typed_data"], sig, user["address"])
            await submit_user_action(r["action"], sig)
        db.update_venue_account(user["id"], self.id, status="ready", agent_address=agent_addr,
                                agent_key_enc=encrypt(agent_key),
                                meta={**self.va(user)["meta"],
                                      "builder_approved": any(r["id"] == "approveBuilderFee"
                                                              for r in reqs)})
        self._traders.pop(user["id"], None)

    def _make_trader(self, user):
        va = self.va(user)
        return HyperliquidTrader(self.hub, user["address"], decrypt(va["agent_key_enc"]),
                                 va["meta"].get("builder_approved", False))

    async def withdraw(self, job, user, amount, ctx: FundCtx):
        """Free collateral -> the user's own Arbitrum wallet via a Relay intent
        (~1 s, ~$0.005) instead of withdraw3 ($1, ~5 min). Two user signatures,
        no gas: Relay's nonce mapping, then a HyperCore sendAsset of the amount
        to Relay's solver. Relay pays out on Arbitrum to the user only: the
        quote's recipient is fixed to the user's address and checked here."""
        body = await rails.relay_pull_quote(self.id, amount, user["address"])
        auth_req, send_req = relay_exit_requests(body, user["address"], amount)
        res = await job.ask({"kind": "sign", "requests": [
            {k: r[k] for k in ("id", "kind", "typed_data", "label")} for r in (auth_req, send_req)]})
        for r in (auth_req, send_req):
            if not res.get(r["id"]):
                raise DepositFailed(f"missing signature for {r['id']}")
            verify_signer(r["typed_data"], res[r["id"]], user["address"])
        await rails.relay_authorize(auth_req["post"], res[auth_req["id"]])
        ctx.note(relay_request_id=body["requestId"], recipient=user["address"])
        await submit_user_action(send_req["action"], res[send_req["id"]])
        ctx.sent()
        deadline = time.time() + 120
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
