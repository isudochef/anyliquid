"""Veranta live driver (see veranta_api.py for the venue facts).

    onboard   the wallet sends two Base transactions once (we drip the ETH gas
              first): setDelegate(our trading key, 90 days) on the
              TradingRouter, and an unlimited USDC approval to TradingStorage.
              Both are built here, not taken from Veranta's API. The key signs
              trade intents; it can never move funds.
    deposit   one Relay fill: Arbitrum USDC -> USDC in the user's own Base
              wallet. That wallet is the Veranta "balance": collateral is pulled
              from it per trade and paid back to it on close.
    trade     market orders as EIP-712 intents from Veranta's tx-builder,
              checked field by field and against their own hash, signed by the
              key and executed gaslessly by Veranta's batched-market service.
    withdraw  USDC from the Base wallet -> Relay deposit address -> Arbitrum.
"""

import asyncio
import logging
import time

import httpx

from .. import cash, rails
from ..auth import decrypt, encrypt
from ..config import settings
from ..db import db
from ..evm_chain import BASE
from . import veranta_api as V
from .base import AccountState, Fill, Position
from .driver import DepositFailed, FundCtx, VenueDriver

log = logging.getLogger("veranta")


def _f(x, scale: float = 1.0) -> float:
    try:
        return float(x) / scale
    except (TypeError, ValueError):
        return 0.0


def parse_trades(rows: list[dict]) -> list[dict]:
    """/v2/positions trades -> plain numbers (USDC 1e6, prices/leverage 1e10)."""
    out = []
    for r in rows:
        t = r.get("trade") or {}
        coll = _f(t.get("initialPosToken"), 1e6) or _f(t.get("positionSizeUSDC"), 1e6)
        lev = _f(t.get("leverage"), V.P10)
        px = _f(t.get("openPrice"), V.P10)
        size = _f(r.get("coinExposure"), V.P10) or (coll * lev / px if px else 0.0)
        out.append({"pair": int(t.get("pairIndex") or 0), "index": int(t.get("index") or 0),
                    "collateral": coll, "leverage": lev, "open": px, "long": bool(t.get("buy")),
                    "size": size, "timestamp": t.get("timestamp"),
                    "liq": _f(r.get("liquidationPrice"), V.P10) or None,
                    "closing": bool((r.get("tradeInfo") or {}).get("beingMarketClosed"))})
    return out


class VerantaTrader:
    def __init__(self, hub, owner: str, key: V.Delegate):
        self.hub, self.owner, self.key = hub, owner, key
        self.http = httpx.AsyncClient(timeout=20)
        self._lock = asyncio.Lock()

    @property
    def src(self) -> V.VerantaMarket:
        return self.hub.ex["veranta"]

    async def close(self):
        await self.http.aclose()

    async def trades(self, pair: int | None = None) -> list[dict]:
        d = await V.txb(self.http, "/v2/positions", trader=self.owner)
        ts = parse_trades(d.get("trades") or [])
        return [t for t in ts if pair is None or t["pair"] == pair]

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool = False) -> Fill:
        vm = self.hub.market(asset, "veranta")
        if not vm:
            return Fill(False, error=f"{asset} not listed on Veranta")
        await self.src._pairs()
        p = self.src.by_index[int(vm.native)]
        if not (p.get("feed", {}).get("attributes", {}).get("isOpen", True)):
            return Fill(False, error=f"the {p['from']} market is closed on Veranta right now")
        async with self._lock:
            try:
                if reduce_only:
                    return await self._close(p, side, qty)
                return await self._open(p, side, qty, leverage)
            except V.VerantaError as e:
                return Fill(False, error=str(e))

    async def _open(self, p: dict, side: str, qty: float, leverage: float) -> Fill:
        px = await self.src.live_price(p)
        lev_rng = p.get("leverages") or {}
        lev = max(float(lev_rng.get("minLeverage") or 1), min(float(leverage), float(lev_rng.get("maxLeverage") or 1)))
        notional = qty * px
        minimum = float(p.get("minLevPosUSDC") or 0)
        if notional < minimum:
            return Fill(False, error=f"Veranta's minimum position is ${minimum:,.0f} "
                                     f"(this one is ${notional:,.2f}); raise the size or leverage")
        collateral = int(notional / lev * 100) / 100          # cents, rounded down
        al = await V.txb(self.http, "/v2/allowance", trader=self.owner)
        if _f(al.get("balanceUsdc")) < collateral:
            return Fill(False, error=f"needs ${collateral:,.2f} USDC in your Base wallet, "
                                     f"it has ${_f(al.get('balanceUsdc')):,.2f}")
        if _f(al.get("allowance"), 1e6) < collateral:
            return Fill(False, error="Veranta isn't approved to use your USDC yet; set it up again")
        intent = await V.txb(self.http, "/v2/intents/open", trader=self.owner, pairIndex=p["index"],
                             side="long" if side == "buy" else "short", orderType="market",
                             collateralUsdc=f"{collateral:.2f}", leverage=f"{lev:g}",
                             openPrice=f"{px:.10g}",         # their own lookup can fail
                             slippagePercent=f"{settings.max_slippage * 100:g}")
        V.check_domain(intent)
        m, t = intent["message"], intent["message"]["_t"]
        # an open request carries the collateral in positionSizeUSDC (initialPosToken
        # is only filled in once the trade is stored on-chain)
        if (t["trader"].lower() != self.owner.lower() or int(t["pairIndex"]) != int(p["index"])
                or bool(t["buy"]) != (side == "buy") or int(m["_type"]) != 0
                or abs(int(t["positionSizeUSDC"]) - round(collateral * 1e6)) > 10
                or abs(int(t["leverage"]) / V.P10 - lev) > 0.01
                or abs(int(t["openPrice"]) / V.P10 / px - 1) > 0.001
                or int(m["_slippageP"]) / V.P10 > settings.max_slippage * 100 + 1e-9):
            raise V.VerantaError("Veranta built a different order than asked; not signing")
        res = await V.execute(self.http, V.MARKET_OPEN, intent, self.key.sign(intent))
        fill_px = _f(res.get("price"), V.P10) or px
        coins = _f(res.get("coinExposure"), V.P10) or _f(res.get("positionSizeUSDC"), 1e6) / fill_px
        fee = coins * fill_px * float(p.get("openFeeP") or 0) / 100
        return Fill(True, coins, fill_px, fee, 0.0, ref=str(res.get("orderId")), raw={"res": res})

    async def _close(self, p: dict, side: str, qty: float) -> Fill:
        ts = [t for t in await self.trades(int(p["index"])) if not t["closing"]]
        held = sum(t["size"] * (1 if t["long"] else -1) for t in ts)
        if not ts or not held:
            return Fill(False, error="no Veranta position to close")
        if (side == "sell") != (held > 0):
            return Fill(False, error="reduce-only order would increase position")
        frac = 1.0 if qty >= abs(held) * 0.999 else qty / abs(held)
        px_now = await self.src.live_price(p)
        done, value, sent, fees, refs = 0.0, 0.0, 0.0, 0.0, []
        for t in ts:
            coll = t["collateral"] if frac >= 1 else int(t["collateral"] * frac * 1e6) / 1e6
            intent = await V.txb(self.http, "/v2/intents/close", trader=self.owner,
                                 pairIndex=p["index"], tradeIndex=t["index"],
                                 openTimestamp=t["timestamp"], collateralToCloseUsdc=f"{coll:.6f}",
                                 expectedPrice=f"{px_now:.10g}")
            V.check_domain(intent)
            m = intent["message"]
            if (str(m["_trader"]).lower() != self.owner.lower() or int(m["_pairIndex"]) != int(p["index"])
                    or int(m["_index"]) != t["index"] or abs(int(m["_amount"]) - round(coll * 1e6)) > 10
                    or abs(int(m["_wantedPrice"]) / V.P10 / px_now - 1) > 0.001):
                raise V.VerantaError("Veranta built a different close than asked; not signing")
            res = await V.execute(self.http, V.MARKET_CLOSE, intent, self.key.sign(intent))
            px = _f(res.get("price"), V.P10)
            part = t["size"] * coll / t["collateral"] if t["collateral"] else 0.0
            done += part
            value += part * px
            sent += _f(res.get("usdcSentToTrader"), 1e6)
            fees += part * px * float(p.get("closeFeeP") or 0) / 100
            refs.append(str(res.get("orderId")))
        avg = value / done if done else None
        return Fill(True, done, avg, fees, 0.0, ref=",".join(refs), raw={"usdc_back": sent})


    # ---- TP/SL (see app/tpsl.py) ------------------------------------------
    async def set_tpsl(self, asset: str, long: bool, qty: float, tp: float | None,
                       sl: float | None) -> dict:
        """TP/SL live on each on-chain trade (Avantis design), executed by
        Veranta's keepers. One signed UpdateTpSlReq per open trade slot of this
        pair, submitted gaslessly through Veranta's operator."""
        vm = self.hub.market(asset, "veranta")
        await self.src._pairs()
        p = self.src.by_index[int(vm.native)]
        async with self._lock:
            ts = [t for t in await self.trades(int(p["index"])) if not t["closing"]]
            if not ts:
                raise RuntimeError("no Veranta position to attach TP/SL to")
            for t in ts:
                await self._update_tpsl(p, t, tp or 0.0, sl or 0.0)
        return {"trades": [t["index"] for t in ts]}

    async def clear_tpsl(self, asset: str, refs: dict | None = None) -> None:
        """SL 0 removes it; TP 0 resets it to the pair's max-gain cap (a Veranta
        trade always has a TP). Closed trades take theirs with them."""
        vm = self.hub.market(asset, "veranta")
        await self.src._pairs()
        p = self.src.by_index[int(vm.native)]
        async with self._lock:
            for t in [t for t in await self.trades(int(p["index"])) if not t["closing"]]:
                await self._update_tpsl(p, t, 0.0, 0.0)

    async def _update_tpsl(self, p: dict, t: dict, tp: float, sl: float) -> None:
        intent = await V.txb(self.http, "/v2/intents/tpsl-update", trader=self.owner,
                             pairIndex=p["index"], tradeIndex=t["index"],
                             takeProfit=f"{tp:.10g}", stopLoss=f"{sl:.10g}")
        V.check_domain(intent)
        m = intent["message"]
        same = lambda raw, want: abs(int(raw) - round(want * V.P10)) <= max(1, round(want * V.P10 * 1e-9))
        if (intent.get("primaryType") != "UpdateTpSlReq"
                or str(m["trader"]).lower() != self.owner.lower()
                or int(m["_pairIndex"]) != int(p["index"]) or int(m["_index"]) != t["index"]
                or not same(m["_newSl"], sl)
                or (tp and not same(m["_newTp"], tp))):      # tp 0 -> Veranta fills in its cap
            raise V.VerantaError("Veranta built a different TP/SL than asked; not signing")
        kind = "tp" if tp else "sl"
        # Veranta's "core API" lives under /core on the same host as /batched-market
        # (verified 2026-12-09: a dummy PUT there is parsed; without /core it's a 404)
        r = await self.http.put(
            f"{settings.veranta_api}/core/price-triggers/global-{kind}-{self.owner}-{p['index']}-{t['index']}",
            json={"userIntent": intent["encodedIntent"], "signedMessage": self.key.sign(intent)},
            headers=V.UA)
        if r.status_code >= 400:
            raise V.VerantaError(f"Veranta refused the TP/SL (HTTP {r.status_code}): {r.text[:200] or 'no reason given'}")


class VerantaDriver(VenueDriver):
    id = "veranta"

    def __init__(self, hub):
        super().__init__(hub)
        self.http = httpx.AsyncClient(timeout=20)

    def _make_trader(self, user):
        return VerantaTrader(self.hub, user["address"], V.Delegate(decrypt(self.va(user)["agent_key_enc"])))

    async def state(self, user) -> AccountState:
        addr = user["address"]
        va = self.va(user)
        until = (va.get("meta") or {}).get("delegate_expires") or 0
        if va["status"] == "ready" and until and until < time.time() + 3 * 86400:
            db.update_venue_account(user["id"], self.id, status="funded")   # renew the key
            self._traders.pop(user["id"], None)
        wallet = await BASE.token_units(V.USDC, addr) / 1e6
        d = await V.txb(self.http, "/v2/positions", trader=addr)
        ts = parse_trades(d.get("trades") or [])
        if not wallet and not ts:
            return AccountState(self.id, False)
        src: V.VerantaMarket = self.hub.ex["veranta"]
        by_pair: dict[int, list[dict]] = {}
        for t in ts:
            by_pair.setdefault(t["pair"], []).append(t)
        equity, out = wallet, []
        for idx, group in by_pair.items():
            p = src.by_index.get(idx)
            mark = src.price(p) if p else None
            signed = sum(t["size"] * (1 if t["long"] else -1) for t in group)
            coll = sum(t["collateral"] for t in group)
            upnl = sum((mark - t["open"]) * t["size"] * (1 if t["long"] else -1) for t in group) if mark else 0.0
            equity += coll + upnl
            if not p or not signed:
                continue
            sym = src._sym(p)
            key = self.hub.by_symbol.get(("veranta", sym))
            if not key:
                continue
            entry = sum(t["open"] * t["size"] for t in group) / sum(t["size"] for t in group)
            notional = sum(t["collateral"] * t["leverage"] for t in group)
            liqs = [t["liq"] for t in group if t["liq"]]
            out.append(Position(self.id, key, sym, signed, entry, mark,
                                notional / coll if coll else None,
                                (max(liqs) if signed > 0 else min(liqs)) if liqs else None,
                                margin=coll, margin_mode="isolated"))
        return AccountState(self.id, True, equity, wallet, out)

    # ---- onboarding ---------------------------------------------------------
    async def onboard(self, job, user):
        addr = user["address"]
        key, secret = V.Delegate.new()
        expires = int(time.time()) + V.DELEGATE_DAYS * 86400
        txs = [V.set_delegate_tx(key.address, expires)]
        al = await V.txb(self.http, "/v2/allowance", trader=addr)
        if _f(al.get("allowance"), 1e6) < 1e9:                 # not already approved
            txs.append(V.approve_tx())
        try:
            await BASE.ensure_gas(addr)
        except Exception as e:
            raise DepositFailed(f"couldn't top up Base gas for setup: {e}")
        res = await job.ask({"kind": "transactions", "label": "Set up Veranta (one time)",
                             "transactions": txs})
        for _ in range(40):                                    # Base blocks are 2 s
            d = await V.txb(self.http, "/v2/delegation", trader=addr, delegate=key.address)
            if d.get("canSignIntents") or d.get("canDelegatedAction"):
                break
            await asyncio.sleep(1.5)
        else:
            raise DepositFailed(f"Veranta hasn't registered the trading key yet "
                                f"(tx {res.get('hashes')}); try again in a minute")
        va = self.va(user)
        db.update_venue_account(user["id"], self.id, agent_address=key.address,
                                agent_key_enc=encrypt(secret), status="ready",
                                meta={**va["meta"], "delegate_expires": expires})
        self._traders.pop(user["id"], None)

    # ---- deposit --------------------------------------------------------------
    async def deposit(self, job, user, q, ctx: FundCtx):
        await self.relay_deposit(job, user, q, ctx, recipient=user["address"], timeout_s=180)
        await self.wait_credit(user, ctx, timeout_s=60)

    # ---- withdraw ---------------------------------------------------------
    async def withdraw(self, job, user, amount, ctx: FundCtx):
        addr = user["address"]
        have = await BASE.token_units(V.USDC, addr)
        units = min(have, int(amount * 1e6))
        if units < 1_000_000:
            raise DepositFailed(f"${have / 1e6:,.2f} USDC in your Base wallet: too little to move")
        await BASE.ensure_gas(addr)
        q = await BASE.relay_exit_quote(V.USDC, addr, units)
        ctx.note(relay_request_id=q["requestId"])
        res = await job.ask({"kind": "transactions",
                             "label": f"Move {units / 1e6:,.2f} USDC from Base to your cash",
                             "transactions": rails.relay_transactions(q)})
        ctx.sent(base_exit_tx=res.get("hashes"))
        t0 = time.time()
        while time.time() - t0 < 300:
            s = await cash.relay_status(q["requestId"])
            if s == "success":
                break
            if s in ("refund", "failure"):
                raise DepositFailed("Relay refunded the transfer to your Base wallet")
            await asyncio.sleep(1.5)
        else:
            raise DepositFailed("Relay has not filled the transfer yet; it will settle or refund")
        ctx.receive = float(q["details"]["currencyOut"]["amountFormatted"])
        ctx.note(receive=ctx.receive)
        await self.wait_cash(user, ctx, timeout_s=120)
        return f"${ctx.receive:,.2f} back in your cash ({time.time() - t0:.0f}s)"
