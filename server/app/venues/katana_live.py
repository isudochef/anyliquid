"""Katana Perps live driver (see katana_api.py for the venue facts).

    onboard   (before money moves) the wallet signs two EIP-712 messages once:
              association with our API account, and a 30-day session key we
              hold. The key signs orders; it can never deposit or withdraw.
              Renewed automatically when it nears expiry.
    deposit   one Relay fill: Arbitrum USDC -> vbUSDC on Katana with destination
              calls that approve the Exchange and deposit for the user. No wallet
              transaction on Katana.
    trade     market orders (the exchange caps them at 0.3% from index), cross
              margin; the fill comes back in the order response.
    withdraw  wallet-signed withdrawal to the user's Katana wallet ($0.05), then
              one vbUSDC transfer to a Relay deposit address -> Arbitrum cash.
              (Katana's own Stargate route to Arbitrum costs ~$4.)
"""

import asyncio
import logging
import time

import httpx

from .. import cash, rails
from ..auth import decrypt, encrypt
from ..config import ARB_USDC, ARBITRUM_CHAIN_ID, settings
from ..db import db
from ..evm_chain import KATANA
from . import katana_api as K
from .base import AccountState, Fill, Position
from .driver import DepositFailed, FundCtx, VenueDriver

log = logging.getLogger("katana")


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


class KatanaTrader:
    def __init__(self, hub, owner: str, key: K.SessionKey):
        self.hub, self.owner, self.key = hub, owner, key
        self.http = httpx.AsyncClient(timeout=20)
        self._lock = asyncio.Lock()

    @property
    def src(self) -> K.KatanaMarket:
        return self.hub.ex["katana"]

    async def close(self):
        await self.http.aclose()

    async def positions(self) -> list[dict]:
        return await K.get(self.http, "/v1/positions", {"wallet": self.owner}, private=True)

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool = False) -> Fill:
        vm = self.hub.market(asset, "katana")
        if not vm:
            return Fill(False, error=f"{asset} not listed on Katana Perps")
        await self.src._markets()
        m = self.src.by_symbol[vm.native]
        if m.get("status") != "active":
            return Fill(False, error=f"{vm.native} is {m.get('status')} on Katana Perps")
        async with self._lock:
            try:
                if reduce_only:
                    pos = next((p for p in await self.positions() if p.get("market") == vm.native), None)
                    held = _f((pos or {}).get("quantity"))
                    if not held:
                        return Fill(False, error="no Katana Perps position to close")
                    if (side == "sell") != (held > 0):
                        return Fill(False, error="reduce-only order would increase position")
                    q = K.floor_to(abs(held) if qty >= abs(held) * 0.999 else qty, m["stepSize"])
                else:
                    q = K.floor_to(qty, m["stepSize"])
                    if q < K.Decimal(m["takerOrderMinimum"]):
                        return Fill(False, error=f"order smaller than Katana Perps' minimum "
                                                 f"({K.pips(m['takerOrderMinimum']).rstrip('0')} {m['baseAsset']})")
                if q <= 0:
                    return Fill(False, error="order smaller than one Katana Perps size step")
                nonce, quantity = K.new_nonce(), K.pips(q)
                params = {"nonce": nonce, "wallet": self.owner, "market": vm.native, "type": "market",
                          "side": side, "quantity": quantity, "delegatedKey": self.key.address}
                if reduce_only:
                    params["reduceOnly"] = True
                td = K.order_td(self.owner, nonce, vm.native, side, quantity, reduce_only, self.key.address)
                o = await K.post(self.http, "/v1/orders", params, self.key.sign(td))
            except K.KatanaError as e:
                return Fill(False, error=f"Katana Perps refused the order: {e.message}")
        filled = _f(o.get("executedQuantity"))
        if filled <= 0:
            return Fill(False, error=f"Katana Perps didn't fill the order ({o.get('status')})",
                        ref=o.get("orderId"), raw={"order": o})
        fee = sum(_f(f.get("fee")) for f in o.get("fills") or [])
        return Fill(True, filled, _f(o.get("avgExecutionPrice")), fee, 0.0, ref=o.get("orderId"),
                    raw={"order": o})


class KatanaDriver(VenueDriver):
    id = "katana"
    onboard_before_funding = True       # association is needed to read the account

    def __init__(self, hub):
        super().__init__(hub)
        self.http = httpx.AsyncClient(timeout=20)

    def _make_trader(self, user):
        return KatanaTrader(self.hub, user["address"], K.SessionKey(decrypt(self.va(user)["agent_key_enc"])))

    async def state(self, user) -> AccountState:
        va = self.va(user)
        until = (va.get("meta") or {}).get("key_expires") or 0
        if va["status"] == "ready" and until and until < time.time() + 86400:
            db.update_venue_account(user["id"], self.id, status="funded")   # renew the session key
            self._traders.pop(user["id"], None)
        if va["status"] not in ("ready", "funded") or not K.configured():
            return AccountState(self.id, False)
        try:
            ws = await K.get(self.http, "/v1/wallets", {"wallet": user["address"]}, private=True)
        except K.KatanaError as e:
            if e.status in (400, 403, 404):
                return AccountState(self.id, False)
            raise
        w = ws[0] if isinstance(ws, list) and ws else (ws if isinstance(ws, dict) else {})
        if not w:
            return AccountState(self.id, False)
        src: K.KatanaMarket = self.hub.ex["katana"]
        out = []
        for p in w.get("positions") or []:
            size = _f(p.get("quantity"))
            m = src.by_symbol.get(p.get("market"))
            if not size or not m:
                continue
            sym = src._sym(m)
            key = self.hub.by_symbol.get(("katana", sym))
            if not key:
                continue
            out.append(Position(self.id, key, sym, size, _f(p.get("entryPrice")),
                                _f(p.get("markPrice")) or None, _f(p.get("leverage")) or None,
                                _f(p.get("liquidationPrice")) or None,
                                margin=_f(p.get("marginRequirement")) or None, margin_mode="cross"))
        return AccountState(self.id, True, _f(w.get("equity")),
                            max(0.0, _f(w.get("availableCollateral"))), out)

    # ---- onboarding ---------------------------------------------------------
    async def onboard(self, job, user):
        if not K.configured():
            raise DepositFailed("Katana Perps isn't set up on this server yet (API key missing)")
        addr = user["address"]
        key, secret = K.SessionKey.new()
        n1, n2 = K.new_nonce(), K.new_nonce()
        assoc, deleg = K.association_td(addr, n1), K.delegate_td(key.address, n2)
        res = await job.ask({"kind": "sign", "requests": [
            {"id": "katana_assoc", "kind": "typed_data", "typed_data": assoc,
             "label": "Link your wallet to Katana Perps"},
            {"id": "katana_key", "kind": "typed_data", "typed_data": deleg,
             "label": "Allow trading on Katana Perps for 30 days (cannot withdraw)"}]})
        for td, sig in ((assoc, res.get("katana_assoc")), (deleg, res.get("katana_key"))):
            if not sig or K.recover(td, sig).lower() != addr.lower():
                raise DepositFailed("Katana Perps setup not signed by your wallet")
        try:
            await K.post(self.http, "/v1/wallets", {"nonce": n1, "wallet": addr}, res["katana_assoc"])
            d = await K.post(self.http, "/v1/delegatedKeys",
                             {"nonce": n2, "wallet": addr, "delegatedKey": key.address, "name": "Anyliquid"},
                             res["katana_key"])
        except K.KatanaError as e:
            raise DepositFailed(f"Katana Perps didn't accept the setup: {e.message}")
        expires = int(_f(d.get("expires")) / 1000) or int(time.time()) + K.KEY_DAYS * 86400
        va = self.va(user)
        db.update_venue_account(user["id"], self.id, agent_address=key.address,
                                agent_key_enc=encrypt(secret), status="ready",
                                meta={**va["meta"], "key_expires": expires})
        self._traders.pop(user["id"], None)

    # ---- deposit --------------------------------------------------------------
    async def _quote_into_account(self, addr: str, spend_units: int) -> dict:
        """Relay EXACT_OUTPUT quote whose fill deposits into Katana Perps, sized
        so the USDC it needs fits in `spend_units` (as Arcus does)."""
        headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
        plain = await rails.relay_quote("katana", spend_units / 1e6, addr, addr)
        target = int(plain["details"]["currencyOut"]["amount"]) - 60_000
        good = None
        for _ in range(5):
            if target < 1_000_000:
                break
            body = {"user": addr, "recipient": addr, "refundTo": addr,
                    "originChainId": ARBITRUM_CHAIN_ID, "destinationChainId": K.CHAIN_ID,
                    "originCurrency": ARB_USDC, "destinationCurrency": K.VBUSDC,
                    "amount": str(target), "tradeType": "EXACT_OUTPUT",
                    "txs": K.deposit_calls(addr, target)}
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)
            d = r.json()
            if r.status_code != 200:
                raise DepositFailed(f"Relay can't route to Katana Perps: {d.get('message', d)}")
            need = int(d["details"]["currencyIn"]["amount"])
            if need <= spend_units:
                d["_target_units"] = target
                good = d
                if spend_units - need <= 20_000:
                    break
                target += spend_units - need - 5_000
            else:
                target -= need - spend_units + 2_000
        if not good:
            raise DepositFailed("couldn't size the Katana Perps deposit; try a slightly larger amount")
        return good

    async def deposit(self, job, user, q, ctx: FundCtx):
        addr = user["address"]
        body = await self._quote_into_account(addr, int(round(q["deposit"] * 1e6)))
        target = body["_target_units"] / 1e6
        ctx.receive = min(ctx.receive, target)
        ctx.note(relay_request_id=body["requestId"], recipient=addr, katana_deposit=target)
        await self.send_usdc(job, user, q, rails.relay_transactions(body),
                             f"Move ${q['deposit']:,.2f} to Katana Perps via Relay", ctx)
        deadline = time.time() + 240
        while time.time() < deadline:
            await asyncio.sleep(2)
            s = await cash.relay_status(body["requestId"])
            if s == "success":
                break
            if s in ("refund", "failure"):
                cash.update_move(ctx.move_id, "refunded")
                raise DepositFailed("Relay could not fill the transfer and refunded it to your wallet")
        else:
            raise DepositFailed("Relay has not filled the transfer yet; it will settle or refund")
        await self.wait_credit(user, ctx, timeout_s=120)

    # ---- withdraw ---------------------------------------------------------
    async def withdraw(self, job, user, amount, ctx: FundCtx):
        addr = user["address"]
        st = await self.state(user)
        amt = min(amount, st.free)
        fees = (await K.get(self.http, "/v1/gasFees")).get("withdrawal") or {}
        fee = _f(fees.get("katana.katana")) or 0.05
        if amt < max(1.0, fee + 0.5):
            raise DepositFailed(f"${st.free:,.2f} free on Katana Perps: too little to move")
        nonce, quantity, max_fee = K.new_nonce(), K.pips(amt), K.pips(fee * 2)
        td = K.withdrawal_td(addr, nonce, quantity, max_fee)
        res = await job.ask({"kind": "sign", "requests": [
            {"id": "katana_withdraw", "kind": "typed_data", "typed_data": td,
             "label": f"Withdraw {amt:,.2f} USDC from Katana Perps to your wallet"}]})
        sig = res.get("katana_withdraw")
        if not sig or K.recover(td, sig).lower() != addr.lower():
            raise DepositFailed("withdrawal not signed by your wallet")
        before = await KATANA.token_units(K.VBUSDC, addr)
        try:
            w = await K.post(self.http, "/v1/withdrawals",
                             {"nonce": nonce, "wallet": addr, "quantity": quantity, "maximumGasFee": max_fee,
                              "bridgeAdapterAddress": K.ZERO, "bridgeAdapterPayload": "0x"}, sig)
        except K.KatanaError as e:
            raise DepositFailed(f"Katana Perps refused the withdrawal: {e.message}")
        ctx.sent(katana_withdrawal_id=w.get("withdrawalId"))
        t0 = time.time()
        while True:
            have = await KATANA.token_units(K.VBUSDC, addr)
            if have - before >= (amt - fee * 2) * 1e6 * 0.99:
                break
            if time.time() - t0 > 180:
                raise DepositFailed("Katana Perps hasn't paid out to your Katana wallet yet; it will "
                                    "be moved to cash when it lands")
            await asyncio.sleep(2)
        ctx.note(katana_vbusdc=have / 1e6)
        await KATANA.ensure_gas(addr)
        q = await KATANA.relay_exit_quote(K.VBUSDC, addr, have)
        ctx.note(relay_request_id=q["requestId"])
        res = await job.ask({"kind": "transactions",
                             "label": f"Move {have / 1e6:,.2f} USDC from Katana to your cash",
                             "transactions": rails.relay_transactions(q)})
        ctx.note(katana_exit_tx=res.get("hashes"))
        t1 = time.time()
        while time.time() - t1 < 300:
            s = await cash.relay_status(q["requestId"])
            if s == "success":
                break
            if s in ("refund", "failure"):
                raise DepositFailed("Relay refunded the transfer to your Katana wallet")
            await asyncio.sleep(1.5)
        else:
            raise DepositFailed("Relay has not filled the transfer yet; it will settle or refund")
        ctx.receive = float(q["details"]["currencyOut"]["amountFormatted"])
        ctx.note(receive=ctx.receive)
        await self.wait_cash(user, ctx, timeout_s=120)
        return f"${ctx.receive:,.2f} back in your cash ({time.time() - t0:.0f}s)"
