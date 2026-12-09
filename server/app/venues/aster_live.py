"""Aster live driver.

Rail: no solver holds inventory on Aster Chain, so there is no intent route
(brief §5). The user's wallet calls the Arbitrum deposit bridge directly:
    USDC.approve(bridge, amount)
    bridge.depositFor(USDC, user, amount, broker=0)   # broker 0 = futures account
Verified 2026-11-15: depositFor(address,address,uint256,uint256) lives in the
EIP-1967 implementation behind 0x9E36…E1d5, and USDC (0xaf88…5831) is a listed
Arbitrum deposit asset with minDeposit 0. Credit takes 1-5 min (3 of 4 Aster
validators must see the deposit). USDC counts as collateral at 99.99% in
multi-asset mode, so no swap is needed.

Onboarding: POST /fapi/v3/registerAndApproveAgent, signed once by the user's
wallet (EIP-712 Message{msg}, domain chainId 56), with canWithdraw=false. This
call is exempt from Aster's "deposit first" rule (-5050), so we run it BEFORE
funding. The agent then signs every V3 call (chainId 1666) with user = owner,
signer = agent, including the balance reads we use to detect the credit.

Source: github.com/asterdex/api-docs (V3 futures doc + demo/aster-deposit-withdrawal.md).
"""

import asyncio
import time
from urllib.parse import quote

import ccxt.async_support as ccxt
import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data

from .. import bsc
from .. import cash as _cash
from .. import rails as _rails
from ..config import settings
from ..auth import decrypt, encrypt, new_agent_key
from ..config import ARB_USDC, ARBITRUM_CHAIN_ID
from ..db import db
from .base import AccountState, Fill, Position
from .driver import DepositFailed, FundCtx, VenueDriver

API = "https://fapi.asterdex.com"
BRIDGE = "0x9E36CB86a159d479cEd94Fa05036f235Ac40E1d5"
DEPOSIT_FOR = "0xcf4a0c5e"           # depositFor(address,address,uint256,uint256)
APPROVE = "0x095ea7b3"
AGENT_NAME = "perpsagg"
AGENT_TTL_MS = 180 * 24 * 3600 * 1000
_DOMAIN_TYPES = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                 {"name": "chainId", "type": "uint256"},
                 {"name": "verifyingContract", "type": "address"}]


def _word(x: str | int) -> str:
    if isinstance(x, int):
        return hex(x)[2:].rjust(64, "0")
    return x.lower().removeprefix("0x").rjust(64, "0")


def deposit_transactions(user: str, amount: float) -> list[dict]:
    units = int(round(amount * 1e6))
    return [
        {"chainId": ARBITRUM_CHAIN_ID, "to": ARB_USDC, "value": "0",
         "data": APPROVE + _word(BRIDGE) + _word(units), "label": "Approve USDC for Aster"},
        {"chainId": ARBITRUM_CHAIN_ID, "to": BRIDGE, "value": "0",
         "data": DEPOSIT_FOR + _word(ARB_USDC) + _word(user) + _word(units) + _word(0),
         "label": "Deposit USDC to Aster"},
    ]


def agent_registration(user: str, agent: str) -> tuple[dict, dict]:
    """(form params without signature, EIP-712 typed data to sign)."""
    params = {"user": user, "nonce": int(time.time() * 1_000_000), "agentName": AGENT_NAME,
              "agentAddress": agent, "expired": int(time.time() * 1000) + AGENT_TTL_MS,
              "signatureChainId": 56, "canSpotTrade": "false", "canPerpTrade": "true",
              "canWithdraw": "false", "ipWhitelist": ""}
    # field order is fixed by the docs' Signature Instructions
    msg = "&".join(f"{k}={params[k]}" for k in
                   ("user", "nonce", "agentName", "agentAddress", "expired", "signatureChainId",
                    "canSpotTrade", "canPerpTrade", "canWithdraw", "ipWhitelist"))
    td = {"domain": {"name": "AsterSignTransaction", "version": "1", "chainId": 56,
                     "verifyingContract": "0x0000000000000000000000000000000000000000"},
          "types": {"Message": [{"name": "msg", "type": "string"}]},
          "primaryType": "Message", "message": {"msg": msg}}
    return params, td


def verify_signer(td: dict, signature: str, expected: str) -> None:
    full = {**td, "types": {**td["types"], "EIP712Domain": _DOMAIN_TYPES}}
    got = Account.recover_message(encode_typed_data(full_message=full), signature=signature)
    if got.lower() != expected.lower():
        raise DepositFailed(f"signature is from {got}, expected {expected}")


_URI_SAFE = "-_.!~*'()"                 # JS encodeURIComponent leaves these as-is

WITHDRAW_TYPES = {"Action": [
    {"name": "type", "type": "string"}, {"name": "destination", "type": "address"},
    {"name": "destination Chain", "type": "string"}, {"name": "token", "type": "string"},
    {"name": "amount", "type": "string"}, {"name": "fee", "type": "string"},
    {"name": "nonce", "type": "uint256"}, {"name": "aster chain", "type": "string"}]}


def withdraw_typed_data(user: str, amount: str, fee: str, nonce: int,
                        chain_id: int = ARBITRUM_CHAIN_ID, chain_name: str = "Arbitrum") -> dict:
    """EIP-712 'Withdraw' action the owner's wallet signs. Destination is pinned
    to the user's own address on Arbitrum (domain chainId = the payout chain)."""
    return {"domain": {"name": "Aster", "version": "1", "chainId": chain_id,
                       "verifyingContract": "0x0000000000000000000000000000000000000000"},
            "types": WITHDRAW_TYPES, "primaryType": "Action",
            "message": {"type": "Withdraw", "destination": user, "destination Chain": chain_name,
                        "token": "USDC", "amount": amount, "fee": fee, "nonce": nonce,
                        "aster chain": "Mainnet"}}


def v3_request(user: str, params: dict) -> tuple[str, dict]:
    """A v3 request signed by the account owner itself (signer = user).
    Same encoding as ccxt's aster.sign: nonce, user, signer, then the params,
    each value URI-encoded; the EIP-712 Message{msg} covers that exact string.
    The nonce is valid for ~30 s, so build this right before asking to sign."""
    final = {"nonce": str(int(time.time() * 1_000_000)), "user": user, "signer": user, **params}
    query = "&".join(f"{k}={quote(str(v), safe=_URI_SAFE)}" for k, v in final.items())
    td = {"domain": {"name": "AsterSignTransaction", "version": "1", "chainId": 1666,
                     "verifyingContract": "0x0000000000000000000000000000000000000000"},
          "types": {"Message": [{"name": "msg", "type": "string"}]},
          "primaryType": "Message", "message": {"msg": query}}
    return query, td


async def register_agent(params: dict, signature: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{API}/fapi/v3/registerAndApproveAgent",
                         data={**params, "signature": signature})
    body = r.json()
    if body.get("code") not in (200, "200"):
        raise DepositFailed(f"Aster rejected agent registration: {body}")
    return body


class _AsterAgentExchange(ccxt.aster):
    """ccxt's Aster V3 signer derives `user` from the signing key, which is
    right only when the owner key signs. With a delegated agent the owner is a
    different address, so report the owner here; `signer` (agent) comes from
    options['signerAddress'] and the agent key still produces the signature."""

    def eth_get_address_from_private_key(self, private_key):
        return self.options["ownerAddress"]


STABLE_ASSETS = ("USDT", "USDC", "USD1", "USDF")


class AsterTrader:
    def __init__(self, hub, owner: str, agent_address: str, agent_key: str):
        src = hub.ex["aster"]
        self.hub = hub
        self.ex = _AsterAgentExchange({
            "privateKey": agent_key, "enableRateLimit": True,
            "options": {"defaultType": "swap", "ownerAddress": owner,
                        "signerAddress": agent_address,
                        # ccxt defaults to ITS builder (0x1F58...) at 0.1% on every
                        # perp order and auto-approves it with our key: off.
                        "builderFee": False, "approvedBuilderFee": True}})
        self.ex.set_markets(src.markets, src.currencies)

    async def close(self):
        await self.ex.close()

    async def v3(self, path: str, method: str = "GET", params: dict | None = None):
        return await self.ex.request(path, "fapiPrivate", method, params or {})

    async def _qty(self, symbol_id: str) -> float:
        for p in await self.v3("v3/positionRisk", params={"symbol": symbol_id}):
            if p.get("symbol") == symbol_id:
                return float(p.get("positionAmt") or 0)
        return 0.0

    async def _fills(self, symbol_id: str, order_id: str) -> tuple[float, float, float] | None:
        """(qty, avg price, fee in USD) from v3/userTrades. The market-order
        response often lacks avgPrice: seen live 2026-11-18, mark recorded
        159.71 vs actual fill 159.84."""
        for _ in range(5):
            try:
                trades = [t for t in await self.v3("v3/userTrades", params={"symbol": symbol_id})
                          if str(t.get("orderId")) == order_id]
            except ccxt.BaseError:
                trades = []
            if trades:
                qty = sum(float(t["qty"]) for t in trades)
                cost = sum(float(t["quoteQty"]) for t in trades)
                fee = sum(float(t.get("commission") or 0) for t in trades)
                return qty, cost / qty if qty else 0.0, fee
            await asyncio.sleep(0.5)
        return None

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool) -> Fill:
        vm = self.hub.market(asset, "aster")
        sid = self.ex.market(vm.symbol)["id"]
        try:
            if not reduce_only:
                await self.ex.set_leverage(int(leverage), vm.symbol)
            amount = float(self.ex.amount_to_precision(vm.symbol, qty))
            before = await self._qty(sid)
            # Aster (Binance-style) rejects a price on market orders (scanner note)
            o = await self.ex.create_order(vm.symbol, "market", side, amount, None,
                                           {"reduceOnly": True} if reduce_only else {})
            filled = float(o.get("filled") or 0)
            avg = float(o.get("average") or 0)
            if not filled:                     # confirm by position delta
                for _ in range(10):
                    filled = abs(await self._qty(sid) - before)
                    if filled:
                        break
                    await asyncio.sleep(0.6)
            fee = None
            if filled and o.get("id"):                 # actual price + fee from the venue
                real = await self._fills(sid, str(o["id"]))
                if real:
                    filled, avg, fee = real
            avg = avg or vm.mark or 0
            return Fill(filled > 0, filled, avg, fee if fee is not None else filled * avg * 4e-4, 0.0,
                        ref=str(o.get("id")), error=None if filled else "fill not confirmed",
                        raw=o.get("info"))
        except ccxt.BaseError as e:
            return Fill(False, error=f"{type(e).__name__}: {e}")

    async def fills_since(self, asset: str, since: float) -> list[dict]:
        """Fills on this market since `since` (unix s), for closes made outside the
        app (TP/SL, liquidation): [{side buy|sell, size, px, fee, ref, t}]."""
        vm = self.hub.market(asset, "aster")
        sid = self.ex.market(vm.symbol)["id"]
        rows = await self.v3("v3/userTrades", params={"symbol": sid, "startTime": int(since * 1000)})
        return [{"side": str(t["side"]).lower(), "size": float(t["qty"]), "px": float(t["price"]),
                 "fee": float(t.get("commission") or 0), "ref": str(t["orderId"]), "t": t["time"] / 1000}
                for t in rows]

    # ---- TP/SL (see app/tpsl.py) ------------------------------------------
    async def set_tpsl(self, asset: str, long: bool, qty: float, tp: float | None,
                       sl: float | None) -> dict:
        """TAKE_PROFIT_MARKET / STOP_MARKET with closePosition=true on the mark
        price: each closes whatever position is open, so `qty` is not needed."""
        vm = self.hub.market(asset, "aster")
        sid = self.ex.market(vm.symbol)["id"]
        ids: list[str] = []
        try:
            for kind, px in (("TAKE_PROFIT_MARKET", tp), ("STOP_MARKET", sl)):
                if not px:
                    continue
                o = await self.v3("v3/order", "POST", {
                    "symbol": sid, "side": "SELL" if long else "BUY", "type": kind,
                    "stopPrice": self.ex.price_to_precision(vm.symbol, px),
                    "closePosition": "true", "workingType": "MARK_PRICE"})
                if not o.get("orderId"):
                    raise RuntimeError(f"{kind}: {o}")
                ids.append(str(o["orderId"]))
        except Exception:
            if ids:
                await self.clear_tpsl(asset, {"ids": ids})
            raise
        return {"ids": ids}

    async def clear_tpsl(self, asset: str, refs: dict | None = None) -> None:
        """Cancel every TP/SL order on this market, ours by id or leftovers."""
        vm = self.hub.market(asset, "aster")
        sid = self.ex.market(vm.symbol)["id"]
        ours = {str(x) for x in (refs or {}).get("ids", [])}
        for o in await self.v3("v3/openOrders", params={"symbol": sid}):
            if str(o["orderId"]) in ours or o.get("closePosition") or o.get("reduceOnly") \
                    or o.get("type") in ("STOP_MARKET", "TAKE_PROFIT_MARKET", "STOP", "TAKE_PROFIT"):
                await self.v3("v3/order", "DELETE", {"symbol": sid, "orderId": str(o["orderId"])})


class AsterDriver(VenueDriver):
    id = "aster"
    onboard_before_funding = True

    def _make_trader(self, user):
        va = self.va(user)
        return AsterTrader(self.hub, user["address"], va["agent_address"],
                           decrypt(va["agent_key_enc"]))

    async def _funding(self, user, t, asset: str, symbol: str) -> float | None:
        """Aster reports funding only as income rows: sum this symbol's since the
        position was opened (first fill after the last close we placed)."""
        last_close = db.one("SELECT MAX(created_at) AS t FROM orders WHERE user_id=? AND venue='aster' "
                            "AND asset=? AND reduce_only=1 AND status='filled'", (user["id"], asset))
        opened = db.one("SELECT MIN(created_at) AS t FROM orders WHERE user_id=? AND venue='aster' "
                        "AND asset=? AND reduce_only=0 AND status='filled' AND created_at>?",
                        (user["id"], asset, (last_close or {}).get("t") or 0))
        if not opened or not opened.get("t"):
            return None
        try:
            rows = await t.v3("v3/income", params={"symbol": symbol, "incomeType": "FUNDING_FEE",
                                                   "startTime": int(opened["t"] * 1000), "limit": 1000})
        except ccxt.BaseError:
            return None
        return sum(float(r.get("income") or 0) for r in rows if isinstance(r, dict))

    async def state(self, user) -> AccountState:
        va = self.va(user)
        if va["status"] != "ready":        # no agent yet -> cannot read the account
            return AccountState("aster", False)
        t = self.trader(user)
        try:
            acct = await t.v3("v3/account")
        except ccxt.BaseError as e:
            if "-5050" in str(e):          # no deposit credited yet
                return AccountState("aster", False)
            raise
        positions = []
        by_id = {vm.native: (a.key, vm) for a in self.hub.assets.values()
                 for vm in a.markets.values() if vm.venue == "aster"}
        for p in await t.v3("v3/positionRisk"):
            size = float(p.get("positionAmt") or 0)
            if not size:
                continue
            key, vm = by_id.get(p["symbol"], (p["symbol"], None))
            iso = p.get("marginType") == "isolated"
            lev = float(p.get("leverage") or 0) or None
            positions.append(Position("aster", key, p["symbol"], size,
                                      float(p.get("entryPrice") or 0),
                                      float(p.get("markPrice") or 0) or (vm.mark if vm else None),
                                      lev,
                                      float(p.get("liquidationPrice") or 0) or None,
                                      margin=float(p.get("isolatedMargin") or 0) if iso else None,
                                      margin_mode="isolated" if iso else "cross",
                                      funding=await self._funding(user, t, key, p["symbol"])))
        # Account totals are USDT-only; a USDC deposit shows up only in its own
        # asset row (seen live 2026-11-18: totals 0, USDC row 10.355). Sum the
        # stablecoin rows (marginBalance includes their unrealized PnL).
        stables = sum(float(a.get("marginBalance") or 0) for a in acct.get("assets", [])
                      if a.get("asset") in STABLE_ASSETS)
        equity = max(float(acct.get("totalMarginBalance") or 0), stables)
        free = float(acct.get("availableBalance") or 0)
        return AccountState("aster", True, equity, free, positions)

    async def withdraw(self, job, user, amount, ctx: FundCtx):
        """Aster's own withdrawal of USDC to the user's Arbitrum wallet. Our agent
        is trade-only (canWithdraw=false; Aster answers -2015), so the OWNER's
        wallet signs both parts: the EIP-712 Withdraw action (destination = their
        own address) and the v3 request (signer = user, ccxt's default mode)."""
        if not self.onboarded(user):
            raise DepositFailed("Aster account not set up in this app")
        t = self.trader(user)
        info = await t.v3("v3/aster/user-withdraw-info", method="POST")    # read-only: agent ok
        chains = ((info.get("balances") or {}).get("USDC") or {}).get("chainBalances") or {}
        limit = lambda cid: float((chains.get(str(cid)) or {}).get("perpMaxWithdrawAmount") or 0)
        # Aster lets money leave by a chain only up to what came in by it. BNB
        # Chain is cheaper ($0.11 vs $0.51) but use it only when it can take the
        # whole amount; otherwise everything goes out via Arbitrum in one go.
        via_bsc = self._bsc_exit(user) and limit(bsc.BSC_CHAIN_ID) >= amount * 0.99
        chain_id, chain_name = (bsc.BSC_CHAIN_ID, "BSC") if via_bsc else (ARBITRUM_CHAIN_ID, "Arbitrum")
        chain = chains.get(str(chain_id)) or {}
        max_amt = limit(chain_id)
        fee = str(chain.get("withdrawFee") or "")
        if not fee or max_amt <= 0:
            raise DepositFailed(f"Aster reports no USDC withdrawable to {chain_name}")
        bsc_before = await bsc.usdc_units(user["address"]) if via_bsc else 0
        amt = min(amount, max_amt)
        if amt <= float(fee) + 0.5:
            raise DepositFailed(f"${amt:.2f} is too little to cover Aster's ${fee} fee")
        # Docs don't say whether `fee` comes out of `amount` or on top: try the
        # full amount, then once more with the fee left behind.
        r, last_err = None, None
        for attempt, a in enumerate((amt, amt - float(fee))):
            amt_s = f"{int(a * 100) / 100:.2f}"               # round down to cents
            user_nonce = int(time.time() * 1_000_000)
            td = withdraw_typed_data(user["address"], amt_s, fee, user_nonce, chain_id, chain_name)
            res = await job.ask({"kind": "sign", "requests": [{
                "id": "aster_withdraw", "kind": "typed_data", "typed_data": td,
                "label": f"Withdraw {amt_s} USDC from Aster to your wallet"
                         f"{' on BNB Chain' if via_bsc else ''} (fee {fee})"}]})
            wsig = res.get("aster_withdraw")
            if not wsig:
                raise DepositFailed("missing signature for the Aster withdrawal")
            verify_signer(td, wsig, user["address"])
            query, req_td = v3_request(user["address"], {
                "chainId": chain_id, "asset": "USDC", "amount": amt_s, "fee": fee,
                "receiver": user["address"], "userNonce": user_nonce, "userSignature": wsig})
            res = await job.ask({"kind": "sign", "requests": [{
                "id": "aster_request", "kind": "typed_data", "typed_data": req_td,
                "label": "Confirm the Aster withdrawal request"}]})
            rsig = res.get("aster_request")
            if not rsig:
                raise DepositFailed("missing signature for the Aster request")
            verify_signer(req_td, rsig, user["address"])
            async with httpx.AsyncClient(timeout=20) as c:
                resp = await c.post(f"{API}/fapi/v3/aster/user-withdraw",
                                    content=f"{query}&signature={rsig}",
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
            body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            if resp.status_code == 200 and body.get("withdrawId"):
                r = body
                break
            last_err = (body or {}).get("msg") or resp.text[:200]
            ctx.note(**{f"aster_attempt_{attempt}": f"{resp.status_code} {last_err}"})
        if r is None:
            raise DepositFailed(f"Aster rejected the withdrawal: {last_err}")
        ctx.receive = float(amt_s) - float(fee)            # conservative: fee out of amount
        ctx.note(receive=ctx.receive, aster_fee=fee, aster_amount=amt_s)
        ctx.sent(aster_withdraw_id=r.get("withdrawId"), route="bsc" if via_bsc else "arbitrum")
        left = amount - float(amt_s)
        note = f"; ${left:,.2f} is still on Aster (its withdrawal limit)" if left > 0.5 else ""
        if via_bsc:
            return await self._bsc_to_cash(job, user, ctx, bsc_before) + note
        await self.wait_cash(user, ctx, timeout_s=600)
        return f"${ctx.receive:,.2f} back in your cash{note}"

    @staticmethod
    def _bsc_exit(user) -> bool:
        ids = settings.aster_bsc_users
        return ids == "*" or str(user["id"]) in {x.strip() for x in ids.split(",")}

    async def _bsc_to_cash(self, job, user, ctx: FundCtx, before: int) -> str:
        """Second half of the BSC exit: wait for Aster's payout on BNB Chain, make
        sure the wallet has BNB for gas, then one transfer to a Relay deposit
        address and Relay pays USDC on Arbitrum."""
        addr = user["address"]
        t0 = time.time()
        expected = int(ctx.receive * 0.97 * 1e18)
        while True:
            units = await bsc.usdc_units(addr)
            if units - before >= expected:
                break
            if time.time() - t0 > 600:
                raise DepositFailed("Aster has not paid out on BNB Chain yet; it will land "
                                    "in your wallet there")
            await asyncio.sleep(2)
        ctx.note(bsc_arrived=units / 1e18, bsc_arrived_s=round(time.time() - t0, 1))
        drip = await bsc.ensure_gas(addr)
        if drip:
            ctx.note(bsc_gas_drip=drip)
        q = await bsc.relay_exit_quote(addr, units)
        ctx.note(relay_request_id=q["requestId"])
        res = await job.ask({"kind": "transactions",
                             "label": f"Move {units / 1e18:,.2f} USDC from BNB Chain to your cash",
                             "transactions": _rails.relay_transactions(q)})
        ctx.note(bsc_tx=res.get("hashes"))
        t1 = time.time()
        while time.time() - t1 < 300:
            s = await _cash.relay_status(q["requestId"])
            if s == "success":
                break
            if s in ("refund", "failure"):
                raise DepositFailed("Relay refunded the transfer to your wallet on BNB Chain")
            await asyncio.sleep(1.5)
        else:
            raise DepositFailed("Relay has not filled the transfer yet; it will settle or refund")
        ctx.receive = float(q["details"]["currencyOut"]["amountFormatted"])
        ctx.note(receive=ctx.receive, relay_s=round(time.time() - t1, 1))
        await self.wait_cash(user, ctx, timeout_s=120)
        return f"${ctx.receive:,.2f} back in your cash (via BNB Chain, {time.time() - t0:.0f}s after Aster)"

    async def onboard(self, job, user):
        agent_addr, agent_key = new_agent_key()
        params, td = agent_registration(user["address"], agent_addr)
        res = await job.ask({"kind": "sign", "requests": [{
            "id": "aster_agent", "kind": "typed_data", "typed_data": td,
            "label": "Allow trading on Aster (cannot withdraw)"}]})
        verify_signer(td, res["aster_agent"], user["address"])
        await register_agent(params, res["aster_agent"])
        db.update_venue_account(user["id"], self.id, status="ready", agent_address=agent_addr,
                                agent_key_enc=encrypt(agent_key))
        self._traders.pop(user["id"], None)

    async def deposit(self, job, user, q, ctx: FundCtx):
        txs = deposit_transactions(user["address"], q["deposit"])
        await self.send_usdc(job, user, q, txs, f"Deposit ${q['deposit']:,.2f} to Aster", ctx)
        await self.wait_credit(user, ctx, timeout_s=900)
