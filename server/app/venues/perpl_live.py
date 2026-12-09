"""Perpl live driver (see perpl_api.py for the venue facts).

    onboard   server makes an Ed25519 key; the wallet signs Perpl's EIP-712
              enrollment once (scope trade: can never withdraw). If the account
              has order forwarding off, the wallet also sends
              allowOrderForwarding(true) on Monad.
    deposit   Relay: Arbitrum USDC -> AUSD in the user's own Monad wallet
              (gasless, one signature), then the wallet sends approve +
              createAccount / depositCollateral on Monad. The Exchange credits
              msg.sender only, so this second leg can't be folded into the Relay
              fill. Our relayer drips the MON for gas first.
    trade     IOC market order (POST /v1/trading/orders, bounded by `ms`
              slippage and a last-execution block), then the outcome is read
              back from order history by its request id.
    withdraw  wallet withdrawCollateral on Monad -> one AUSD transfer to a
              Relay deposit address -> USDC in cash on Arbitrum.
"""

import asyncio
import json
import logging
import time

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct

from .. import cash, rails
from ..auth import decrypt, encrypt
from ..config import settings
from ..db import db
from ..evm_chain import MONAD, call_uint, erc20_approve
from . import perpl_api as P
from .base import AccountState, Fill, Position
from .driver import DepositFailed, FundCtx, VenueDriver

log = logging.getLogger("perpl")
ORDER_WAIT_S = 25
FILL_PRICE_WAIT_S = 45     # position already shows the fill: wait this long for the price


async def onchain_account(address: str) -> tuple[int, float, float]:
    """(account id, balance, locked) straight from the Exchange contract; id 0
    when the wallet has no Perpl account. Needs no API key."""
    data = P.SEL["getAccountByAddr"] + address.lower().removeprefix("0x").rjust(64, "0")
    try:
        out = (await MONAD.eth_call(P.EXCHANGE, data)).removeprefix("0x")
    except Exception as e:
        if "revert" in str(e).lower():
            return 0, 0.0, 0.0
        raise
    if len(out) < 192:
        return 0, 0.0, 0.0
    w = [int(out[i:i + 64], 16) for i in range(0, 192, 64)]
    return w[0], P.amount(w[1]), P.amount(w[2])


def liq_price(side: int, entry: float, size: float, collateral: float, mmf: float) -> float | None:
    """Isolated: liquidated when collateral + PnL falls to mmf x notional."""
    if size <= 0:
        return None
    px = (entry * size - collateral) / (size * (1 - mmf)) if side == 1 \
        else (entry * size + collateral) / (size * (1 + mmf))
    return px if px > 0 else None


class PerplTrader:
    def __init__(self, hub, owner: str, key: P.PerplKey):
        self.hub, self.owner, self.key = hub, owner, key
        self.http = httpx.AsyncClient(timeout=15)
        self._rq = 0
        self._lock = asyncio.Lock()

    @property
    def src(self) -> P.PerplMarket:
        return self.hub.ex["perpl"]

    async def close(self):
        await self.http.aclose()

    async def wallet(self) -> dict | None:
        return await P.signed(self.http, self.key, "GET", "/v1/trading/wallet")

    async def account(self) -> dict | None:
        w = await self.wallet()
        accs = (w or {}).get("as") or []
        return accs[0] if accs else None

    async def positions(self) -> list[dict]:
        d = await P.signed(self.http, self.key, "GET", "/v1/trading/positions")
        return [p for p in (d or {}).get("d") or [] if p.get("st") == 1]

    async def order_by_rq(self, rq: int) -> dict | None:
        d = await P.signed(self.http, self.key, "GET", "/v1/trading/order-history?count=25")
        for o in (d or {}).get("d") or []:
            if o.get("rq") == rq:
                return o
        return None

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool = False) -> Fill:
        vm = self.hub.market(asset, "perpl")
        if not vm:
            return Fill(False, error=f"{asset} not listed on Perpl")
        m = self.src.by_id[int(vm.native)]
        sd = m["config"]["size_decimals"]
        async with self._lock:
            acc = await self.account()
            if not acc:
                return Fill(False, error="no Perpl account yet: deposit first")
            if not acc.get("fw", True):
                return Fill(False, error="order forwarding is off on this Perpl account")
            before = next((p for p in await self.positions() if p["mkt"] == m["id"]), None)
            if reduce_only:
                pos = before
                if not pos:
                    return Fill(False, error="no Perpl position to close")
                held = P.scale_sz(m, pos["s"])
                if (side == "sell") != (pos["sd"] == 1):
                    return Fill(False, error="reduce-only order would increase position")
                kind = P.CLOSE_LONG if pos["sd"] == 1 else P.CLOSE_SHORT
                size = pos["s"] if qty >= held * 0.999 else int(qty * 10 ** sd)
            else:
                kind = P.OPEN_LONG if side == "buy" else P.OPEN_SHORT
                size = int(qty * 10 ** sd)            # round down: stay inside the margin
            if size <= 0:
                return Fill(False, error="order smaller than one Perpl size unit")
            lev = max(100, min(int(round(leverage * 100)), int(m["config"]["initial_margin"])))
            head = await self.src.head_block()
            self._rq = rq = max(self._rq, int(acc.get("lfr") or 0)) + 1
            spec = {"rq": rq, "mkt": m["id"], "acc": acc["id"], "t": kind, "p": 0, "s": size,
                    "ms": int(min(m.get("order_max_market_slippage_bps") or 100,
                                  settings.max_slippage * 1e4)),
                    "fl": P.FLAG_IOC, "lv": lev,
                    # last execution block, counted from Perpl's own view of the
                    # chain (a public RPC runs a few blocks ahead of it and the
                    # gateway refuses lb > its head + order_ttl_blocks)
                    "lb": head + int(m.get("order_ttl_blocks") or 20) * 6 // 10}
            if settings.perpl_builder_id and settings.perpl_builder_fee_per_100k and not reduce_only:
                spec["bf"] = settings.perpl_builder_fee_per_100k
            body = json.dumps({"d": [spec]}, separators=(",", ":")).encode()
            res = await P.signed(self.http, self.key, "POST", "/v1/trading/orders", body)
            err = (((res or {}).get("statuses") or [{}])[0].get("error") or "").lower()
            if "exec block" in err:              # head moved under us: once more, tighter
                spec["lb"] = await self.src.head_block() + 4
                body = json.dumps({"d": [spec]}, separators=(",", ":")).encode()
                res = await P.signed(self.http, self.key, "POST", "/v1/trading/orders", body)
        st = ((res or {}).get("statuses") or [{}])[0] if res else {}
        top = (res or {}).get("status") or {}
        if top.get("code") or st.get("code"):
            return Fill(False, error=f"Perpl refused the order: {st.get('error') or top.get('error')}",
                        raw={"spec": spec, "res": res})
        # Perpl's order history can trail the fill by 30 s or more; its positions
        # feed is quicker. Watch both: once the position shows the change, the
        # order filled, and we only wait (longer) for its exact price.
        def signed_size(p):
            return 0 if not p else (p["s"] if p["sd"] == 1 else -p["s"])
        want = size if kind in (P.OPEN_LONG, P.CLOSE_SHORT) else -size
        start = signed_size(before)
        deadline = time.time() + ORDER_WAIT_S
        o, moved, n = None, False, 0
        while time.time() < deadline:
            await asyncio.sleep(0.6)
            o = await self.order_by_rq(rq)
            if o and o.get("st") in P.FINAL:
                break
            n += 1
            if not moved and n % 3 == 0:
                now = next((p for p in await self.positions() if p["mkt"] == m["id"]), None)
                if abs(signed_size(now) - start - want) <= max(1, abs(want) * 0.01):
                    moved = True
                    deadline = time.time() + FILL_PRICE_WAIT_S
        if (not o or o.get("st") not in P.FINAL) and moved:
            log.warning("perpl rq %s: position changed but order history hasn't caught up", rq)
            try:                                  # approximate price: the book's mid right now
                b = await self.src.fetch_order_book(vm.symbol, 1)
                px = (b["bids"][0][0] + b["asks"][0][0]) / 2
            except Exception:
                px = P.scale_px(m, before["ep"]) if before else 0.0
            return Fill(True, P.scale_sz(m, size), px, 0.0, 0.0, ref=f"rq:{rq}",
                        raw={"spec": spec, "approx_price": True,
                             "note": "filled per Perpl positions; order history lagging"})
        if not o or o.get("st") not in P.FINAL:
            return Fill(False, error="Perpl hasn't confirmed the order yet; check Positions in a "
                                     "moment", ref=f"rq:{rq}", raw={"spec": spec, "order": o})
        filled = P.scale_sz(m, o.get("fs"))
        if filled <= 0:
            why = P.FAILURES.get(o.get("fr")) or P.REASONS.get(o.get("sr")) or f"status {o.get('st')}/{o.get('sr')}"
            return Fill(False, error=f"Perpl didn't fill the order: {why}", ref=str(o.get("oid")),
                        raw={"spec": spec, "order": o})
        fee, bfee = P.amount(o.get("f")), P.amount(o.get("bfa"))
        return Fill(True, filled, P.scale_px(m, o.get("fp")), fee - bfee, bfee, ref=str(o.get("oid")),
                    raw={"rq": rq, "order": o})


    async def fills_since(self, asset: str, since: float) -> list[dict]:
        """Fills on this market since `since` (unix s), for closes made outside the
        app (TP/SL, liquidation): [{side buy|sell, size, px, fee, ref, t}]."""
        vm = self.hub.market(asset, "perpl")
        m = self.src.by_id[int(vm.native)]
        d = await P.signed(self.http, self.key, "GET", "/v1/trading/fills?count=100")
        out = []
        for f in (d or {}).get("d") or []:
            t = float((f.get("at") or {}).get("t") or 0) / 1000
            if f.get("mkt") != m["id"] or t < since or f.get("p") is None:
                continue
            side = "buy" if f.get("t") in (P.OPEN_LONG, P.CLOSE_SHORT) else "sell"
            out.append({"side": side, "size": P.scale_sz(m, f["s"]), "px": P.scale_px(m, f["p"]),
                        "fee": P.amount(f.get("f")), "ref": str(f.get("oid")), "t": t})
        return out

    # ---- TP/SL (see app/tpsl.py) ------------------------------------------
    async def _post(self, specs: list[dict]) -> list[dict]:
        body = json.dumps({"d": specs}, separators=(",", ":")).encode()
        res = await P.signed(self.http, self.key, "POST", "/v1/trading/orders", body)
        top = (res or {}).get("status") or {}
        if top.get("code"):
            raise RuntimeError(f"Perpl: {top.get('error') or top}")
        return (res or {}).get("statuses") or []

    async def set_tpsl(self, asset: str, long: bool, qty: float, tp: float | None,
                       sl: float | None) -> dict:
        """Trigger orders kept and fired by Perpl's servers: reduce-only Close
        orders with a mark-price condition (tpc), linked to the position (lp)
        so Perpl cancels them when it closes. Sized to the position now
        (tpsl.REAPPLY_ON_ADD re-places them when it grows)."""
        vm = self.hub.market(asset, "perpl")
        m = self.src.by_id[int(vm.native)]
        pd = m["config"]["price_decimals"]
        async with self._lock:
            acc = await self.account()
            pos = next((p for p in await self.positions() if p["mkt"] == m["id"]), None)
            if not acc or not pos:
                raise RuntimeError("no Perpl position to attach TP/SL to")
            specs = []
            for px, cond in ((tp, P.GTE_MARK if long else P.LTE_MARK), (sl, P.LTE_MARK if long else P.GTE_MARK)):
                if not px:
                    continue
                self._rq = rq = max(self._rq, int(acc.get("lfr") or 0)) + 1
                specs.append({"rq": rq, "mkt": m["id"], "acc": acc["id"],
                              "t": P.CLOSE_LONG if long else P.CLOSE_SHORT, "p": 0, "s": pos["s"],
                              "tp": int(round(px * 10 ** pd)), "tpc": cond, "lp": pos["pid"],
                              "fl": P.FLAG_IOC, "lv": 0, "lb": 0})   # lb 0: required for triggers
            statuses = await self._post(specs)
        errs = [s.get("error") or s.get("code") for s in statuses if s.get("code") or s.get("error")]
        if errs or len(statuses) != len(specs):
            await self.clear_tpsl(asset)                 # never leave half a TP/SL behind
            raise RuntimeError(f"Perpl TP/SL: {'; '.join(map(str, errs)) or statuses}")
        return {"rq": [s["rq"] for s in specs]}

    async def clear_tpsl(self, asset: str, refs: dict | None = None) -> None:
        """Cancel every untriggered trigger order on this market."""
        vm = self.hub.market(asset, "perpl")
        m = self.src.by_id[int(vm.native)]
        async with self._lock:
            acc = await self.account()
            if not acc:
                return
            d = await P.signed(self.http, self.key, "GET", "/v1/trading/orders")
            mine = [o for o in (d or {}).get("d") or []
                    if o.get("mkt") == m["id"] and o.get("tp") and not o.get("r")]
            if not mine:
                return
            head = await self.src.head_block()
            specs = []
            for o in mine:
                self._rq = rq = max(self._rq, int(acc.get("lfr") or 0)) + 1
                specs.append({"rq": rq, "mkt": m["id"], "acc": acc["id"], "oid": o["oid"], "t": P.CANCEL,
                              "s": 0, "fl": 0, "lv": 0,
                              "lb": head + int(m.get("order_ttl_blocks") or 20) * 6 // 10})
            await self._post(specs)


class PerplDriver(VenueDriver):
    id = "perpl"

    def _make_trader(self, user):
        va = self.va(user)
        return PerplTrader(self.hub, user["address"],
                           P.PerplKey(decrypt(va["agent_key_enc"]), va["meta"]["api_key"]))

    def _has_key(self, user) -> bool:
        va = self.va(user)
        return bool(va.get("agent_key_enc") and va["meta"].get("api_key"))

    async def state(self, user) -> AccountState:
        if not self._has_key(user):
            acc_id, bal, _ = await onchain_account(user["address"])
            return AccountState(self.id, acc_id > 0, bal, bal, [])
        t = self.trader(user)
        acc, pos = await asyncio.gather(t.account(), t.positions())
        if not acc:
            return AccountState(self.id, False)
        bal, locked = P.amount(acc.get("b")), P.amount(acc.get("lb"))
        out, equity = [], bal
        for p in pos:
            m = t.src.by_id.get(p["mkt"])
            sym = t.src._sym(m) if m else None
            key = self.hub.by_symbol.get(("perpl", sym)) if sym else None
            if not m or not key:
                continue
            size = P.scale_sz(m, p["s"])
            entry, coll = P.scale_px(m, p["ep"]), P.amount(p.get("c"))
            vm = self.hub.market(key, "perpl")
            q = Position(self.id, key, sym, size if p["sd"] == 1 else -size, entry,
                         vm.mark if vm else None, (p.get("lv") or 0) / 100 or None,
                         liq_price(p["sd"], entry, size, coll, P.maintenance_fraction(m)),
                         margin=coll, margin_mode="isolated",
                         funding=None)
            out.append(q)
            equity += coll + q.upnl
        return AccountState(self.id, True, equity, max(0.0, bal - locked), out)

    async def onboard(self, job, user):
        """Two signatures in one prompt: Perpl's sign-in (creates the profile,
        accepts their terms) and the trading-key enrollment."""
        addr = user["address"]
        key, secret = P.PerplKey.new()
        login, (td, mac, wallet_td) = await asyncio.gather(
            P.signin_payload(addr), P.enrollment_payload(addr, key, "Anyliquid"))
        res = await job.ask({"kind": "sign", "requests": [
            {"id": "perpl_signin", "kind": "message", "message": login["message"],
             "label": "Sign in to Perpl and accept its terms of use"},
            {"id": "perpl_key", "kind": "typed_data", "typed_data": wallet_td,
             "label": "Allow trading on Perpl (cannot withdraw)"}]})
        s_in, s_key = res.get("perpl_signin"), res.get("perpl_key")
        if not s_in or not s_key:
            raise DepositFailed("missing signature for Perpl")
        got = Account.recover_message(encode_defunct(text=login["message"]), signature=s_in)
        got2 = Account._recover_hash(P.typed_digest(td), signature=s_key)
        if got.lower() != addr.lower() or got2.lower() != addr.lower():
            raise DepositFailed(f"signature is from {got}/{got2}, expected {addr}")
        try:
            await P.signin(addr, login, s_in)
            token = await P.enroll(addr, key, td, mac, s_key)
        except P.PerplHTTPError as e:
            raise DepositFailed(f"Perpl didn't accept the trading key: {e}")
        db.update_venue_account(user["id"], self.id, agent_address=key.public_hex,
                                agent_key_enc=encrypt(secret),
                                meta={**self.va(user)["meta"], "api_key": token})
        self._traders.pop(user["id"], None)
        acc = await self.trader(user).account()
        if acc and not acc.get("fw", True):
            await MONAD.ensure_gas(addr)
            await job.ask({"kind": "transactions", "label": "Turn on API trading for your Perpl account",
                           "transactions": [{**call_uint(MONAD.chain_id, P.EXCHANGE,
                                                         P.SEL["allowOrderForwarding"], 1),
                                             "label": "Allow order forwarding"}]})
        db.update_venue_account(user["id"], self.id, status="ready")

    async def deposit(self, job, user, q, ctx: FundCtx):
        addr = user["address"]
        before = await MONAD.token_units(P.AUSD, addr)
        body = await self.relay_deposit(job, user, q, ctx, recipient=addr, timeout_s=180)
        expected = float(body["details"]["currencyOut"]["amount"])
        t0 = time.time()
        while True:
            units = await MONAD.token_units(P.AUSD, addr)
            if units - before >= expected * 0.99:
                break
            if time.time() - t0 > 120:
                raise DepositFailed("AUSD hasn't reached your Monad wallet yet; it will be "
                                    "deposited to Perpl when it lands")
            await asyncio.sleep(1)
        ctx.note(monad_ausd=units / 1e6)
        if units < 10 * 10 ** P.AUSD_DECIMALS:
            raise DepositFailed(f"Perpl needs at least 10 AUSD per deposit; {units / 1e6:.2f} "
                                "is in your Monad wallet")
        drip = await MONAD.ensure_gas(addr)
        if drip:
            ctx.note(monad_gas_drip=drip)
        acc_id, *_ = await onchain_account(addr)
        fn = "depositCollateral" if acc_id else "createAccount"
        txs = [{**erc20_approve(P.AUSD, P.EXCHANGE, units, MONAD.chain_id), "label": "Approve AUSD"},
               {**call_uint(MONAD.chain_id, P.EXCHANGE, P.SEL[fn], units),
                "label": "Deposit to Perpl" if acc_id else "Open your Perpl account"}]
        res = await job.ask({"kind": "transactions", "label": f"Deposit {units / 1e6:,.2f} AUSD to Perpl",
                             "transactions": txs})
        ctx.note(monad_txs=res.get("hashes"))
        await self.wait_credit(user, ctx, timeout_s=90)

    async def withdraw(self, job, user, amount, ctx: FundCtx):
        addr = user["address"]
        st = await self.state(user)
        amt = min(amount, st.free)
        if amt < 1:
            raise DepositFailed(f"${st.free:,.2f} free on Perpl: too little to move")
        units = int(amt * 10 ** P.AUSD_DECIMALS)
        await MONAD.ensure_gas(addr)
        before = await MONAD.token_units(P.AUSD, addr)
        res = await job.ask({"kind": "transactions", "label": f"Withdraw {units / 1e6:,.2f} AUSD from Perpl",
                             "transactions": [{**call_uint(MONAD.chain_id, P.EXCHANGE,
                                                           P.SEL["withdrawCollateral"], units),
                                               "label": "Withdraw from Perpl"}]})
        ctx.sent(monad_withdraw_tx=res.get("hashes"))
        t0 = time.time()
        while True:
            have = await MONAD.token_units(P.AUSD, addr)
            if have - before >= units * 0.99:
                break
            if time.time() - t0 > 90:
                raise DepositFailed("the Perpl withdrawal hasn't reached your Monad wallet yet")
            await asyncio.sleep(1)
        q = await MONAD.relay_exit_quote(P.AUSD, addr, have)
        ctx.note(relay_request_id=q["requestId"], monad_ausd=have / 1e6)
        res = await job.ask({"kind": "transactions",
                             "label": f"Move {have / 1e6:,.2f} AUSD from Monad to your cash",
                             "transactions": rails.relay_transactions(q)})
        ctx.note(monad_exit_tx=res.get("hashes"))
        t1 = time.time()
        while time.time() - t1 < 300:
            s = await cash.relay_status(q["requestId"])
            if s == "success":
                break
            if s in ("refund", "failure"):
                raise DepositFailed("Relay refunded the transfer to your wallet on Monad")
            await asyncio.sleep(1.5)
        else:
            raise DepositFailed("Relay has not filled the transfer yet; it will settle or refund")
        ctx.receive = float(q["details"]["currencyOut"]["amountFormatted"])
        ctx.note(receive=ctx.receive)
        await self.wait_cash(user, ctx, timeout_s=120)
        return f"${ctx.receive:,.2f} back in your cash ({time.time() - t0:.0f}s)"
