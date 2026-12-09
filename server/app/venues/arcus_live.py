"""Arcus live driver (see arcus_api.py for the venue facts).

    onboard   (before any money moves) the wallet signs Arcus's EIP-712 key
              registration once: a trade-only Ed25519 key that can never
              withdraw. If the address has no perps access yet, the user types
              an invite code, which the key redeems for that wallet.
    deposit   one Relay fill: Arbitrum USDC -> USDG on Robinhood Chain, with
              destination calls that approve Arcus's deposit proxy and deposit
              for the user (the proxy credits any owner). Gasless on our side,
              one signature, no wallet transaction on Robinhood Chain.
    trade     IOC limit at the best price +/- MAX_SLIPPAGE (market orders must
              be IOC with a protective price anyway); cross margin, leverage set
              per market first; outcome read back from GET /v1/order/{id}.
    withdraw  wallet-signed EIP-712 withdraw (to self) -> USDG in the user's
              Robinhood Chain wallet in seconds -> one USDG transfer to a Relay
              deposit address -> USDC in cash. Our relayer drips the ETH gas.
"""

import asyncio
import logging
import math
import secrets
import time

import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data

from .. import cash, rails
from ..auth import decrypt, encrypt
from ..config import ARB_USDC, ARBITRUM_CHAIN_ID, settings
from ..db import db
from ..evm_chain import ROBINHOOD
from . import arcus_api as A
from .base import AccountState, Fill, Position
from .driver import DepositFailed, FundCtx, VenueDriver

TPSL_TTL_S = 28 * 86400      # TP/SL legs need a goodTilTime; tpsl.refresh re-places them
TPSL_BOUND = 0.09            # market leg's price bound vs its trigger (Arcus allows 10%)

log = logging.getLogger("arcus")
ORDER_WAIT_S = 20
INVITE_TRIES = 3


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def cross_liq(size: float, mark: float, mmf: float, equity: float, other_maint: float) -> float | None:
    """Cross margin: the account is liquidated when equity falls to the total
    maintenance requirement. Holding the other positions still, solve
    equity + size*(L - mark) = mmf*|size|*L + other_maint for L."""
    denom = size - mmf * abs(size)
    if not size or not denom:
        return None
    px = (other_maint - equity + size * mark) / denom
    return px if px > 0 else None


def _recover(td: dict, sig: str) -> str:
    return Account.recover_message(encode_typed_data(full_message=A.full_typed(td)), signature=sig)


class ArcusTrader:
    def __init__(self, hub, owner: str, key: A.ArcusKey):
        self.hub, self.owner, self.key = hub, owner.lower(), key
        self.http = httpx.AsyncClient(timeout=15)
        self._lock = asyncio.Lock()
        self._lev: dict[int, int] = {}

    @property
    def src(self) -> A.ArcusMarket:
        return self.hub.ex["arcus"]

    async def close(self):
        await self.http.aclose()

    async def account(self) -> dict | None:
        st, acc = await A.account(self.http, self.owner)
        return acc

    async def _leverage(self, m: dict, want: float) -> None:
        """Arcus leverage is a per-market integer cap that sets the initial
        margin. Round up (less margin than asked never), within the market max."""
        mid = m["marketId"]
        top = max(1, int(1 / float(m["initialMarginFraction"]) + 1e-9))
        lev = max(1, min(math.ceil(want - 1e-9), top))
        if not self._lev:
            try:
                d = await A.get(self.http, "/v1/leverages", {"address": self.owner, "accountIndex": 0})
                self._lev = {x["marketId"]: int(_f(x["leverage"])) for x in d.get("leverages") or []}
            except A.ArcusHTTPError:
                pass
        if self._lev.get(mid) == lev:
            return
        try:
            await A.signed_call(self.http, self.key, "/v1/setLeverage",
                                {"address": self.owner, "accountIndex": 0, "marketId": mid,
                                 "leverage": lev}, self.owner)
            self._lev[mid] = lev
        except A.ArcusHTTPError as e:                 # e.g. UNDERCOLLATERALIZED with a position open
            log.warning("arcus setLeverage %s %sx: %s", m["marketDisplayName"], lev, e)

    async def order(self, oid: str) -> dict | None:
        try:
            return await A.get(self.http, f"/v1/order/{oid}", {"address": self.owner, "accountIndex": 0})
        except A.ArcusHTTPError as e:
            if e.status == 404:
                return None
            raise

    async def fills_of(self, oid: str) -> list[dict]:
        d = await A.get(self.http, "/v1/fills", {"address": self.owner, "accountIndex": 0, "limit": 50})
        return [f for f in d.get("fills") or [] if f.get("orderId") == oid]

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool = False) -> Fill:
        vm = self.hub.market(asset, "arcus")
        if not vm:
            return Fill(False, error=f"{asset} not listed on Arcus")
        await self.src._markets()                     # current tick tiers, marks, status
        m = self.src.by_id[int(vm.native)]
        if m.get("status") != "ONLINE":
            return Fill(False, error=f"{m['marketDisplayName']} is {str(m.get('status')).lower()} on Arcus")
        async with self._lock:
            acc = await self.account()
            if not acc:
                return Fill(False, error="no Arcus account yet: deposit first")
            if reduce_only:
                pos = (acc.get("positions") or {}).get(str(m["marketId"]))
                held = abs(_f((pos or {}).get("size")))
                if not pos or held <= 0:
                    return Fill(False, error="no Arcus position to close")
                if (side == "sell") != (_f(pos["size"]) > 0):
                    return Fill(False, error="reduce-only order would increase position")
                q = A.floor_qty(m, held if qty >= held * 0.999 else qty)
            else:
                q = A.floor_qty(m, qty)               # round down: stay inside the margin
                await self._leverage(m, leverage)
            if q <= 0 or q < A.Decimal(m.get("minOrderSize") or "0"):
                return Fill(False, error=f"order smaller than Arcus's minimum "
                                         f"({m.get('minOrderSize')} {m['baseAsset']})")
            book = await self.src.fetch_order_book(vm.symbol, 5)
            top = (book["asks"] if side == "buy" else book["bids"]) or []
            if not top:
                return Fill(False, error="Arcus order book is empty")
            slip = settings.max_slippage
            px = A.snap_price(m, top[0][0] * (1 + slip if side == "buy" else 1 - slip), side)
            if not reduce_only and q * px < A.Decimal(m.get("minOrderNotional") or "0"):
                return Fill(False, error=f"minimum order ${m['minOrderNotional']} on Arcus")
            ts = time.time_ns()
            good_til = int(time.time() * 1e6) + 40 * 86400 * 10 ** 6   # >= 1 month, even for IOC
            cid = secrets.token_hex(16)
            payload = A.order_payload(self.owner, m, side, px, q, reduce_only, good_til, ts, cid)
            body = {"address": self.owner, "accountIndex": 0, "marketId": m["marketId"],
                    "orderSide": "BUY" if side == "buy" else "SELL", "orderType": "LIMIT",
                    "quantity": A.dstr(q), "price": A.dstr(px), "timeInForce": "IOC",
                    "goodTilTime": str(good_til), "timestamp": ts, "clientId": cid,
                    "reduceOnly": reduce_only}
            status, res = await A.signed_order(self.http, self.key, "/v1/placeOrder", payload,
                                               body, ts, self.owner)
        if status >= 400 or not res.get("orderId"):
            msg = res.get("error") or res.get("rejectReason") or res
            if A.NO_ACCESS in str(msg):
                msg = "this wallet has no Arcus perps access (invite code needed)"
            return Fill(False, error=f"Arcus refused the order: {msg}", raw={"body": body, "res": res})
        oid = res["orderId"]
        o, deadline = res if res.get("status") in A.FINAL else None, time.time() + ORDER_WAIT_S
        while (not o or o.get("status") not in A.FINAL) and time.time() < deadline:
            await asyncio.sleep(0.5)
            o = await self.order(oid)
        if not o or o.get("status") not in A.FINAL:
            return Fill(False, error="Arcus hasn't confirmed the order yet; check Positions in a "
                                     "moment", ref=oid, raw={"body": body, "order": o})
        filled = _f(o.get("filledSize"))
        if filled <= 0:
            why = o.get("rejectReason") or o.get("cancelReason") or o.get("status")
            return Fill(False, error=f"Arcus didn't fill the order: {why}", ref=oid,
                        raw={"body": body, "order": o})
        fee = 0.0
        for _ in range(6):                            # fills land a moment after the order
            fs = await self.fills_of(oid)
            if sum(_f(f.get("size")) for f in fs) >= filled * 0.999:
                fee = sum(_f(f.get("fee")) for f in fs)
                break
            await asyncio.sleep(0.5)
        return Fill(True, filled, _f(o.get("avgFillPrice")) or float(px), fee, 0.0, ref=oid,
                    raw={"order": o})


    async def fills_since(self, asset: str, since: float) -> list[dict]:
        """Fills on this market since `since` (unix s), for closes made outside the
        app (TP/SL, liquidation): [{side buy|sell, size, px, fee, ref, t}]."""
        vm = self.hub.market(asset, "arcus")
        d = await A.get(self.http, "/v1/fills", {"address": self.owner, "from": int(since * 1e6)})
        out = []
        for f in d.get("fills") or []:
            if int(f.get("marketId", -1)) != int(vm.native):
                continue
            out.append({"side": str(f["side"]).lower(), "size": _f(f["size"]), "px": _f(f["price"]),
                        "fee": _f(f.get("fee")), "ref": str(f.get("orderId")),
                        "t": float(f.get("createdAt") or 0) / 1e6})
        return out

    # ---- TP/SL (see app/tpsl.py) ------------------------------------------
    async def set_tpsl(self, asset: str, long: bool, qty: float, tp: float | None,
                       sl: float | None) -> dict:
        """Position TP/SL: batchPlaceOrders grouping positionTpsl, quantity 0
        (the engine sizes each leg to the whole position when it fires),
        MARKET legs triggered by the mark price, each signed with op 4. Arcus
        allows one TP and one SL per market, so clear_tpsl runs first."""
        vm = self.hub.market(asset, "arcus")
        await self.src._markets()
        m = self.src.by_id[int(vm.native)]
        side = "sell" if long else "buy"
        ts = time.time_ns()
        good_til = int(time.time() * 1e6) + TPSL_TTL_S * 10 ** 6
        orders = []
        for kind, px in (("TAKE_PROFIT", tp), ("STOP_LOSS", sl)):
            if not px:
                continue
            stop = A.snap_price(m, px, "buy")                 # trigger on its tick
            # worst fill once triggered: must be within 10% of stopPrice (Arcus rule)
            bound = A.snap_price(m, px * (1 - TPSL_BOUND if long else 1 + TPSL_BOUND), side)
            cid = secrets.token_hex(16)
            payload = A.order_payload(self.owner, m, side, bound, A.Decimal(0), True, good_til, ts, cid, op=4)
            orders.append({"address": self.owner, "accountIndex": 0, "marketId": m["marketId"],
                           "orderSide": "BUY" if side == "buy" else "SELL", "orderType": "MARKET",
                           "quantity": "0", "price": A.dstr(bound), "timeInForce": "IOC",
                           "tpslType": kind, "stopPrice": A.dstr(stop), "reduceOnly": True,
                           "timestamp": ts, "goodTilTime": str(good_til), "clientId": cid,
                           "signature": self.key.sign_hex(payload)})
        async with self._lock:
            status, res = await A.signed_batch(self.http, self.key,
                                               {"grouping": "positionTpsl", "orders": orders}, ts, self.owner)
        rows = res.get("responses") or []
        bad = [r for r in rows if str(r.get("status")).upper() in ("ERROR", "REJECTED")]
        if status >= 400 or bad or len(rows) != len(orders):
            msg = "; ".join(str(r.get("error") or r.get("status")) for r in bad) or res.get("error") or res
            if any(r.get("orderId") for r in rows):          # never leave half a TP/SL behind
                try:
                    await self.clear_tpsl(asset)
                except Exception as e:
                    log.warning("arcus TP/SL rollback %s: %s", asset, e)
            raise RuntimeError(f"Arcus TP/SL: {msg}")
        return {"ids": [str(r.get("orderId")) for r in rows if r.get("orderId")]}

    async def clear_tpsl(self, asset: str, refs: dict | None = None) -> None:
        """Cancel every untriggered TP/SL on this market (ours or leftovers)."""
        vm = self.hub.market(asset, "arcus")
        await self.src._markets()
        m = self.src.by_id[int(vm.native)]
        d = await A.get(self.http, "/v1/openOrders", {"address": self.owner, "status": "UNTRIGGERED"})
        for o in d.get("orders") or []:
            if int(o.get("marketId", -1)) != int(m["marketId"]) or not o.get("tpslType"):
                continue
            ts = time.time_ns()
            body = {"kind": "orderId", "orderId": str(o["orderId"]), "address": self.owner,
                    "marketId": m["marketId"], "accountIndex": 0}
            async with self._lock:
                status, res = await A.signed_order(self.http, self.key, "/v1/cancelOrder",
                                                   A.cancel_payload(self.owner, m, str(o["orderId"]), ts),
                                                   body, ts, self.owner)
            if status >= 400:
                raise RuntimeError(f"Arcus cancel {o['orderId']}: {res.get('error') or res}")


class ArcusDriver(VenueDriver):
    id = "arcus"
    onboard_before_funding = True     # access (invite code) is settled before money moves

    def __init__(self, hub):
        super().__init__(hub)
        self.http = httpx.AsyncClient(timeout=15)
        self.access: dict[int, bool] = {}            # user id -> can trade perps (last read)

    def _make_trader(self, user):
        return ArcusTrader(self.hub, user["address"], A.ArcusKey(decrypt(self.va(user)["agent_key_enc"])))

    async def state(self, user) -> AccountState:
        st, acc = await A.account(self.http, user["address"])
        self.access[user["id"]] = st != "no_access"
        va = self.va(user)
        until = (va.get("meta") or {}).get("key_valid_until_ms") or 0
        if va["status"] == "ready" and until and until < (time.time() + 86400) * 1000:
            db.update_venue_account(user["id"], self.id, status="funded")   # renew the key
            self._traders.pop(user["id"], None)
        if st != "ok":
            return AccountState(self.id, False)
        src: A.ArcusMarket = self.hub.ex["arcus"]
        equity = _f(acc.get("equity"))
        rows = []
        for p in (acc.get("positions") or {}).values():
            m = src.by_id.get(int(p["marketId"]))
            size = _f(p.get("size"))
            if not m or not size:
                continue
            mark = _f(p.get("markPx")) or _f(m.get("markPrice"))
            rows.append((p, m, size, mark, abs(size) * mark * _f(m.get("maintenanceMarginFraction"))))
        maint = sum(r[4] for r in rows)
        out = []
        for p, m, size, mark, mm in rows:
            sym = src._sym(m)
            key = self.hub.by_symbol.get(("arcus", sym))
            if not key:
                continue
            cross = str(p.get("marginMode") or "CROSS").upper() == "CROSS"
            out.append(Position(
                self.id, key, sym, size, _f(p.get("averageEntryPrice")), mark or None,
                _f(p.get("leverage")) or None,
                cross_liq(size, mark, _f(m.get("maintenanceMarginFraction")), equity, maint - mm)
                if cross else None,
                margin=_f(p.get("marginUsed")) or None,
                margin_mode="cross" if cross else "isolated"))
        return AccountState(self.id, True, equity, max(0.0, _f(acc.get("freeCollateral"))), out)

    # ---- onboarding ---------------------------------------------------------
    async def onboard(self, job, user):
        addr = user["address"]
        key, secret = A.ArcusKey.new()
        valid_until = int((time.time() + A.KEY_DAYS * 86400 - 3600) * 1000)
        nonce = str(time.time_ns())
        td = A.api_key_typed_data(key, "Anyliquid", valid_until, nonce)
        res = await job.ask({"kind": "sign", "requests": [
            {"id": "arcus_key", "kind": "typed_data", "typed_data": td,
             "label": "Allow trading on Arcus (cannot withdraw)"}]})
        sig = res.get("arcus_key")
        if not sig:
            raise DepositFailed("missing signature for Arcus")
        got = _recover(td, sig)
        if got.lower() != addr.lower():
            raise DepositFailed(f"signature is from {got}, expected {addr}")
        r = await self.http.post(f"{settings.arcus_api}/v1/createApiKey", headers=A.UA, content=A.canon({
            "address": addr, "publicKey": key.public_hex, "apiWalletName": "Anyliquid",
            "validUntil": valid_until, "nonce": nonce, "accountIndex": 0, "signature": A.rsv(sig)}))
        if r.status_code >= 400:
            raise DepositFailed(f"Arcus didn't accept the trading key: {A._err(r)}")
        for _ in range(30):                           # a new key takes a moment to authenticate
            keys = (await A.get(self.http, "/v1/apiKeys", {"address": addr.lower()})).get("apiKeys") or []
            if any(k.get("apiKey") == key.public_hex for k in keys):
                break
            await asyncio.sleep(1)
        va = self.va(user)
        db.update_venue_account(user["id"], self.id, agent_address=key.public_hex,
                                agent_key_enc=encrypt(secret),
                                meta={**va["meta"], "key_valid_until_ms": valid_until})
        self._traders.pop(user["id"], None)
        await self._ensure_access(job, user, key)
        db.update_venue_account(user["id"], self.id, status="ready")

    async def _ensure_access(self, job, user, key: A.ArcusKey) -> None:
        addr = user["address"].lower()
        st, _ = await A.account(self.http, addr)
        error = None
        for _ in range(INVITE_TRIES):
            if st != "no_access":
                self.access[user["id"]] = True
                return
            res = await job.ask({"kind": "input", "id": "invite_code", "label": "Arcus invite code",
                                 "message": "Arcus perps are invite-only for now. Enter an invite "
                                            "code from a trader already on Arcus. It unlocks this "
                                            "account once; no money has moved yet.",
                                 "placeholder": "Invite code", "error": error})
            code = str(res.get("invite_code") or "").strip()
            if not code:
                raise DepositFailed("Arcus needs an invite code to trade")
            try:
                await A.signed_call(self.http, key, "/v1/affiliate/redeemInvite",
                                    {"address": addr, "inviteCode": code}, addr)
            except A.ArcusHTTPError as e:
                if e.status == 409 and "already" in e.message.lower():
                    st = "ok"
                    continue
                error = ("Too many tries. Wait a minute and try again." if e.status == 429 else
                         "That code has already been used." if e.status == 409 else
                         f"Arcus didn't accept that code ({e.message}).")
                continue
            for _ in range(45):                       # access applies in ~30 s
                st, _ = await A.account(self.http, addr)
                if st != "no_access":
                    break
                await asyncio.sleep(2)
            if st == "no_access":
                raise DepositFailed("Arcus accepted the invite code but hasn't turned on trading "
                                    "yet. Try again in a minute; the code is already applied.")
        if st == "no_access":
            raise DepositFailed(error or "Arcus needs an invite code to trade")
        self.access[user["id"]] = True

    # ---- deposit --------------------------------------------------------------
    async def _check_contracts(self) -> None:
        vault = (await ROBINHOOD.eth_call(A.DEPOSIT_PROXY, A.PROXY_VAULT_SEL))[-40:]
        token = (await ROBINHOOD.eth_call(A.DEPOSIT_PROXY, A.PROXY_TOKEN_SEL))[-40:]
        if "0x" + vault != A.BRIDGE_VAULT or "0x" + token != A.USDG:
            raise DepositFailed("Arcus's deposit contract changed; deposits are paused until "
                                "it's checked")

    async def _quote_into_account(self, addr: str, spend_units: int) -> dict:
        """Relay EXACT_OUTPUT quote whose fill deposits into Arcus, sized so the
        USDC it needs fits in `spend_units`."""
        headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
        plain = await rails.relay_quote("arcus", spend_units / 1e6, addr, addr)
        out = plain["details"]["currencyOut"]
        target = int(out["amount"]) - 60_000          # destination calls cost ~$0.05 more
        good = None
        for _ in range(5):
            if target < 1_000_000:
                break
            body = {"user": addr, "recipient": addr, "refundTo": addr,
                    "originChainId": ARBITRUM_CHAIN_ID, "destinationChainId": A.CHAIN_ID,
                    "originCurrency": ARB_USDC, "destinationCurrency": A.USDG,
                    "amount": str(target), "tradeType": "EXACT_OUTPUT",
                    "txs": A.deposit_calls(addr, target)}
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)
            d = r.json()
            if r.status_code != 200:
                raise DepositFailed(f"Relay can't route to Arcus: {d.get('message', d)}")
            need = int(d["details"]["currencyIn"]["amount"])
            if need <= spend_units:
                d["_target_units"] = target
                good = d
                if spend_units - need <= 20_000:      # within 2 cents of the budget
                    break
                target += spend_units - need - 5_000
            else:
                target -= need - spend_units + 2_000
        if not good:
            raise DepositFailed("couldn't size the Arcus deposit; try a slightly larger amount")
        return good

    async def deposit(self, job, user, q, ctx: FundCtx):
        addr = user["address"]
        await self._check_contracts()
        body = await self._quote_into_account(addr, int(round(q["deposit"] * 1e6)))
        target = body["_target_units"] / 1e6
        ctx.receive = min(ctx.receive, target)
        txs = rails.relay_transactions(body)
        ctx.note(relay_request_id=body["requestId"], recipient=addr, arcus_deposit=target)
        await self.send_usdc(job, user, q, txs, f"Move ${q['deposit']:,.2f} to Arcus via Relay", ctx)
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
        try:
            await self.wait_credit(user, ctx, timeout_s=90)
        except DepositFailed:
            stray = await ROBINHOOD.token_units(A.USDG, addr)
            if stray >= 1_000_000:
                ctx.note(robinhood_usdg=stray / 1e6)
                raise DepositFailed(f"Relay delivered {stray / 1e6:,.2f} USDG to your Robinhood "
                                    "Chain wallet but Arcus hasn't credited it; it is safe there")
            raise

    # ---- withdraw ---------------------------------------------------------
    async def withdraw(self, job, user, amount, ctx: FundCtx):
        addr = user["address"]
        st = await self.state(user)
        amt = min(amount, st.free)
        if amt < 1:
            raise DepositFailed(f"${st.free:,.2f} free on Arcus: too little to move")
        quantums = A.quote_units(amt)
        units = quantums // 10 ** (A.QUOTE_DECIMALS - A.USDG_DECIMALS)
        nonce = str(time.time_ns())
        td = A.withdraw_typed_data(addr, quantums, nonce)
        res = await job.ask({"kind": "sign", "requests": [
            {"id": "arcus_withdraw", "kind": "typed_data", "typed_data": td,
             "label": f"Withdraw {units / 1e6:,.2f} USDG from Arcus to your wallet"}]})
        sig = res.get("arcus_withdraw")
        if not sig or _recover(td, sig).lower() != addr.lower():
            raise DepositFailed("withdrawal not signed by your wallet")
        before = await ROBINHOOD.token_units(A.USDG, addr)
        r = await self.http.post(f"{settings.arcus_api}/v1/withdraw", headers=A.UA, content=A.canon({
            "ethereumAddress": addr, "accountIndex": 0, "amount": str(quantums), "nonce": nonce,
            "signature": A.rsv(sig)}))
        if r.status_code >= 400:
            raise DepositFailed(f"Arcus refused the withdrawal: {A._err(r)}")
        wid = (r.json() or {}).get("withdrawalId")
        ctx.sent(arcus_withdrawal_id=wid)
        t0 = time.time()
        while True:
            have = await ROBINHOOD.token_units(A.USDG, addr)
            if have - before >= units * 0.99:
                break
            if wid and int(time.time() - t0) % 6 == 0:
                rows = (await A.get(self.http, "/v1/accountTransferUpdates",
                                    {"address": addr.lower(), "limit": 10})).get("accountTransferUpdates") or []
                row = next((x for x in rows if x.get("id") == wid), None)
                if row and str(row.get("status", "")).startswith("REJECTED"):
                    cash.update_move(ctx.move_id, "cancelled")
                    raise DepositFailed(f"Arcus rejected the withdrawal: {row['status']}")
            if time.time() - t0 > 120:
                raise DepositFailed("the Arcus withdrawal hasn't reached your Robinhood Chain "
                                    "wallet yet; it will be moved to cash when it lands")
            await asyncio.sleep(1)
        ctx.note(robinhood_usdg=have / 1e6)
        await ROBINHOOD.ensure_gas(addr)
        q = await ROBINHOOD.relay_exit_quote(A.USDG, addr, have)
        ctx.note(relay_request_id=q["requestId"])
        res = await job.ask({"kind": "transactions",
                             "label": f"Move {have / 1e6:,.2f} USDG from Robinhood Chain to your cash",
                             "transactions": rails.relay_transactions(q)})
        ctx.note(robinhood_exit_tx=res.get("hashes"))
        t1 = time.time()
        while time.time() - t1 < 300:
            s = await cash.relay_status(q["requestId"])
            if s == "success":
                break
            if s in ("refund", "failure"):
                raise DepositFailed("Relay refunded the transfer to your wallet on Robinhood Chain")
            await asyncio.sleep(1.5)
        else:
            raise DepositFailed("Relay has not filled the transfer yet; it will settle or refund")
        ctx.receive = float(q["details"]["currencyOut"]["amountFormatted"])
        ctx.note(receive=ctx.receive)
        await self.wait_cash(user, ctx, timeout_s=120)
        return f"${ctx.receive:,.2f} back in your cash ({time.time() - t0:.0f}s)"
