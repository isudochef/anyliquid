"""RISEx live driver (see risex_api.py for the venue facts).

    onboard   (before any money moves) if the wallet has no RISEx access yet,
              the wallet signs RISEx's redeem sentence for our own referral
              code (settings.risex_invite_code); only if that code is refused
              is the user asked to type one. Then the wallet signs EIP-712 RegisterSigner
              once for a trading key we hold (it signs per-order permits; it
              cannot withdraw).
    deposit   one gasless USDC transfer on Arbitrum to the user's RISEx deposit
              address (LayerZero, credited straight into the exchange account
              in ~3-5 min). RISEx's minimum is $20.
    trade     IOC limit at the best price +/- MAX_SLIPPAGE, cross margin,
              leverage set per market first; the fill comes back in the
              place-order response (the matching is on-chain and synchronous).
    withdraw  the wallet signs a CollateralManager permit; RISEx pulls the USDC
              from the exchange account and bridges it to Arbitrum. No gas,
              $1 fee, a few minutes.
"""

import asyncio
import logging
import math
import secrets
import time

import httpx
from eth_abi import decode, encode
from eth_utils import keccak

from .. import cash
from ..auth import decrypt, encrypt
from ..config import ARB_USDC, settings
from ..db import db
from ..evm_chain import RISE
from .. import rails
from . import risex_api as R
from .base import AccountState, Fill, Position, epoch_s
from .driver import DepositFailed, FundCtx, VenueDriver

log = logging.getLogger("risex")
INVITE_TRIES = 3
PERMIT_TTL_S = 300
NOT_REGISTERED = "not registered"


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


async def _sel_call(to: str, sig: str, types: list, args: list, out: list) -> tuple:
    data = "0x" + keccak(text=sig)[:4].hex() + encode(types, args).hex()
    return decode(out, bytes.fromhex((await RISE.eth_call(to, data)).removeprefix("0x")))


class Venue:
    """Per-process cache of what RISEx says to fetch at runtime."""

    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self._cfg: tuple[float, dict, dict] = (0.0, {}, {})

    async def config(self) -> tuple[dict, dict]:
        """(EIP-712 domain, contract addresses), refreshed every 10 min."""
        at, dom, addrs = self._cfg
        if time.time() - at > 600 or not dom:
            d = await R.get(self.http, "/v1/auth/eip712-domain")
            sc = await R.get(self.http, "/v1/system/config")
            dom = {"name": d["name"], "version": d["version"], "chainId": int(d["chain_id"]),
                   "verifyingContract": d["verifying_contract"]}
            addrs = sc["addresses"]
            if int(sc["chain"]["chain_id"]) != R.CHAIN_ID or dom["chainId"] != R.CHAIN_ID:
                raise DepositFailed("RISEx reports an unexpected chain; trading is paused")
            if sc.get("is_maintenance_mode"):
                raise DepositFailed("RISEx is in maintenance; try again shortly")
            self._cfg = (time.time(), dom, addrs)
        return dom, addrs


class RisexTrader:
    def __init__(self, hub, venue: Venue, owner: str, signer: R.Signer):
        self.hub, self.v, self.owner, self.signer = hub, venue, owner, signer
        self.http = venue.http
        self._lock = asyncio.Lock()
        self._last: tuple[int, int] | None = None      # last (anchor, bit) we signed

    @property
    def src(self) -> R.RisexMarket:
        return self.hub.ex["risex"]

    async def close(self):
        pass

    async def _nonce(self, fresh: bool = False) -> tuple[int, int]:
        st = await R.get(self.http, f"/v1/nonce-state/{self.owner}")
        a, i = int(st["nonce_anchor"]), int(st["current_bitmap_index"])
        if not fresh and self._last and (a, i) <= self._last:
            a, i = self._last[0], self._last[1] + 1  # the indexer can trail our last permit
        if i > 207:
            a, i = a + 1, 0
        self._last = (a, i)
        return a, i

    async def permit(self, action_hash: bytes, fresh: bool = False) -> dict:
        dom, addrs = await self.v.config()
        a, i = await self._nonce(fresh)
        deadline = int(time.time()) + PERMIT_TTL_S
        sig = self.signer.sign(R.witness_td(dom, self.owner, addrs["router"], action_hash, a, i, deadline))
        return {"account": self.owner, "signer": self.signer.address, "nonce_anchor": str(a),
                "nonce_bitmap_index": i, "deadline": deadline, "signature": R.compact_b64(sig)}

    async def _send(self, path: str, body: dict, action_hash: bytes, key: str = "permit") -> dict:
        """POST a permit-signed action; retries the two transient failures
        RISEx documents (fresh account not indexed yet, nonce raced)."""
        last = None
        for attempt in range(4):
            try:
                return await R.post(self.http, path, {**body, key: await self.permit(action_hash, attempt > 0)})
            except R.RisexHTTPError as e:
                last = e
                if NOT_REGISTERED in e.message or "Nonce" in e.message:
                    await asyncio.sleep(1.5)
                    continue
                raise
        raise last

    async def portfolio(self) -> dict:
        return await R.get(self.http, "/v1/portfolio/details", {"account": self.owner})

    async def _leverage(self, m: dict, want: float, current: float) -> None:
        top = max(1, int(_f(m["config"].get("max_leverage")) or 1))
        lev = max(1, min(math.ceil(want - 1e-9), top, 255))
        if int(current) == lev:
            return
        mid = int(m["market_id"])
        try:
            await self._send("/v1/account/leverage", {"market_id": str(mid), "leverage": str(lev)},
                             R.leverage_hash(mid, lev), key="permit_params")
        except R.RisexHTTPError as e:                 # e.g. not enough margin with a position open
            log.warning("risex leverage %s %sx: %s", m["display_name"], lev, e)

    async def _fee(self, order_id: str) -> float:
        for _ in range(6):                            # the indexer lags the chain by a moment
            try:
                d = await R.get(self.http, "/v1/trade-history", {"account": self.owner, "limit": 20})
                rows = [t for t in d.get("trades") or [] if t.get("order_id") == order_id]
                if rows:
                    return sum(_f(t.get("fee")) for t in rows)
            except R.RisexHTTPError:
                pass
            await asyncio.sleep(0.7)
        return 0.0

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool = False) -> Fill:
        vm = self.hub.market(asset, "risex")
        if not vm:
            return Fill(False, error=f"{asset} not listed on RISEx")
        await self.src._markets()
        m = self.src.by_id[int(vm.native)]
        if m.get("reduce_only") and not reduce_only:
            return Fill(False, error=f"{R.base_of(m)} is close-only on RISEx right now")
        mid = int(m["market_id"])
        async with self._lock:
            pf = await self.portfolio()
            pos = next((p for p in pf.get("positions") or [] if str(p.get("market_id")) == str(mid)), {})
            held = _f(pos.get("size"))
            if reduce_only:
                if not held:
                    return Fill(False, error="no RISEx position to close")
                if (side == "sell") != (held > 0):
                    return Fill(False, error="reduce-only order would increase position")
                steps = R.floor_steps(m, abs(held) if qty >= abs(held) * 0.999 else qty)
            else:
                steps = R.floor_steps(m, qty)
                await self._leverage(m, leverage, _f(pos.get("leverage")))
            step = float(m["config"]["step_size"])
            if steps <= 0 or steps * step < _f(m["config"].get("min_order_size")) * 0.999999:
                return Fill(False, error=f"order smaller than RISEx's minimum "
                                         f"({m['config'].get('min_order_size')} {R.base_of(m)})")
            book = await self.src.fetch_order_book(vm.symbol, 5)
            top = (book["asks"] if side == "buy" else book["bids"]) or []
            if not top:
                return Fill(False, error="RISEx order book is empty")
            slip = settings.max_slippage
            ticks = R.price_ticks(m, top[0][0] * (1 + slip if side == "buy" else 1 - slip), side)
            sell = side == "sell"
            od = R.pack_order(mid, steps, ticks, sell, reduce_only)
            body = {"market_id": mid, "size_steps": steps, "price_ticks": ticks, "side": int(sell),
                    "post_only": False, "reduce_only": reduce_only, "stp_mode": 0, "order_type": 1,
                    "time_in_force": 3}
            try:
                res = await self._send("/v1/orders/place", body, R.place_hash(od))
            except R.RisexHTTPError as e:
                return Fill(False, error=f"RISEx refused the order: {e.message}", raw={"body": body})
        filled = R.from_wad(res.get("filled_quantity"))
        if filled <= 0:
            return Fill(False, error=f"RISEx didn't fill the order: {res.get('message') or 'no liquidity in range'}",
                        ref=res.get("order_id"), raw={"body": body, "res": res})
        px = R.from_wad(res.get("avg_filled_price")) or ticks * float(m["config"]["step_price"])
        fee = await self._fee(res.get("order_id"))
        return Fill(True, filled, px, fee, 0.0, ref=res.get("order_id"),
                    raw={"res": res, "tx": res.get("tx_hash")})


    async def fills_since(self, asset: str, since: float) -> list[dict]:
        """Fills on this market since `since` (unix s), for closes made outside the
        app (TP/SL, liquidation): [{side buy|sell, size, px, fee, ref, t}]."""
        mid = await self._market_id(asset)
        d = await R.get(self.http, "/v1/trade-history", {"account": self.owner, "limit": 100})
        out = []
        for t in d.get("trades") or []:
            ts = epoch_s(t.get("time"))                          # RISEx: nanoseconds
            if str(t.get("market_id")) != str(mid) or ts < since:
                continue
            s = str(t.get("side") or "").upper()
            out.append({"side": "buy" if s in ("BUY", "0") else "sell", "size": _f(t.get("size")),
                        "px": _f(t.get("price")), "fee": _f(t.get("fee")), "ref": str(t.get("order_id")),
                        "t": ts, "liquidation": bool(t.get("is_liquidation"))})
        return out

    # ---- TP/SL (see app/tpsl.py) ------------------------------------------
    async def _market_id(self, asset: str) -> int:
        vm = self.hub.market(asset, "risex")             # same lookup as place()
        await self.src._markets()
        return int(self.src.by_id[int(vm.native)]["market_id"])

    async def set_tpsl(self, asset: str, long: bool, qty: float, tp: float | None,
                       sl: float | None) -> dict:
        """POST /v1/orders/tpsl per leg: size_percent_bps 10000 (the full
        position, resized as it changes), market on the mark price, signed by
        the trading key. RISEx executes it through its OperatorHub, which the
        wallet allowed once (RisexDriver.ensure_tpsl_allowance)."""
        dom, _ = await self.v.config()
        mid = await self._market_id(asset)
        ids: list[str] = []
        try:
            for kind, px in (("TAKE_PROFIT", tp), ("STOP_LOSS", sl)):
                if not px:
                    continue
                b = {"account": self.owner, "market_id": str(mid), "side": "SELL" if long else "BUY",
                     "size": "0", "stop_type": kind, "order_type": "MARKET",
                     "stop_price": f"{px:.10g}", "limit_price": "0", "stop_price_option": "MARK_PRICE",
                     "tif": "IOC", "deadline": int(time.time()) + PERMIT_TTL_S, "size_percent_bps": 10000}
                sig = self.signer.sign(R.place_tpsl_td(dom, b))
                res = await R.post(self.http, "/v1/orders/tpsl",
                                   {**b, "signer": self.signer.address,
                                    "signature": "0x" + sig.signature.hex().removeprefix("0x")})
                if not res.get("order_id"):
                    raise RuntimeError(f"RISEx TP/SL: {res}")
                ids.append(str(res["order_id"]))
        except Exception:
            if ids:
                try:
                    await self.clear_tpsl(asset)
                except Exception as e:
                    log.warning("risex TP/SL rollback %s: %s", asset, e)
            raise
        return {"ids": ids}

    async def clear_tpsl(self, asset: str, refs: dict | None = None) -> None:
        """Cancel every accepted TP/SL on this market (RISEx's cancel-all)."""
        dom, _ = await self.v.config()
        mid = await self._market_id(asset)
        deadline = int(time.time()) + PERMIT_TTL_S
        sig = self.signer.sign(R.cancel_all_tpsl_td(dom, self.owner, mid, deadline))
        await R.post(self.http, "/v1/orders/tpsl/cancel-all", {
            "account": self.owner, "market_id": str(mid), "signer": self.signer.address,
            "signature": "0x" + sig.signature.hex().removeprefix("0x"), "deadline": deadline})


class RisexDriver(VenueDriver):
    id = "risex"
    onboard_before_funding = True     # access (invite code) is settled before money moves

    def __init__(self, hub):
        super().__init__(hub)
        self.http = httpx.AsyncClient(timeout=20)
        self.venue = Venue(self.http)
        self.access: dict[int, bool] = {}            # user id -> has RISEx access (last read)

    @property
    def house_invite(self) -> str:
        """Our own referral code; with it a new wallet is unlocked without typing one."""
        return settings.risex_invite_code

    def _make_trader(self, user):
        return RisexTrader(self.hub, self.venue, user["address"],
                           R.Signer(decrypt(self.va(user)["agent_key_enc"])))

    async def ensure_tpsl_allowance(self, job, user) -> None:
        """RISEx executes TP/SL through its OperatorHub, which the wallet must
        allow once: a budget (notional it may fill) until an expiry. An active
        allowance can't be replaced before it expires, so we only ask when
        there is none or it has expired."""
        addr = user["address"]
        st = await R.get(self.http, "/v1/auth/allowance-status", {"account": addr})
        if st.get("status") == "active" and int(st.get("allowance_expiry") or 0) > time.time() + 86400:
            return
        if st.get("status") == "active":
            log.warning("risex TP/SL allowance for user %s expires within a day", user["id"])
            return
        if job is None:
            raise RuntimeError("RISEx needs a one-time approval for TP/SL: set it again from the position")
        dom, addrs = await self.venue.config()
        operator = addrs.get("operator_hub") or addrs.get("operatorHub")
        if not operator:
            raise RuntimeError("RISEx didn't publish its TP/SL executor address")
        ns = await R.get(self.http, f"/v1/nonce-state/{addr.lower()}")
        anchor, bit = int(ns["nonce_anchor"]), int(ns["current_bitmap_index"])
        if bit > 207:
            anchor, bit = anchor + 1, 0
        expiry = int(time.time()) + R.TPSL_ALLOWANCE_DAYS * 86400
        budget = R.TPSL_BUDGET_USD * 10 ** 18
        td = R.permit_single_td(dom, addr, operator, budget, expiry, anchor, bit)
        res = await job.ask({"kind": "sign", "requests": [
            {"id": "risex_tpsl", "kind": "typed_data", "typed_data": td,
             "label": "Let RISEx run your take profit / stop loss (one time)"}]})
        sig = res.get("risex_tpsl")
        if not sig:
            raise RuntimeError("missing signature for RISEx TP/SL")
        if R.recover(td, sig).lower() != addr.lower():
            raise RuntimeError("that signature isn't from your wallet")
        out = await R.post(self.http, "/v1/auth/approve-single", {
            "account": addr, "operator": operator, "budget": str(budget), "allowance_expiry": expiry,
            "nonce_anchor": str(anchor), "nonce_bitmap_index": bit,
            "signature": "0x" + sig.removeprefix("0x")})
        if not out.get("success"):
            raise RuntimeError(f"RISEx didn't accept the TP/SL approval: {out}")

    async def has_access(self, user) -> bool:
        d = await R.get(self.http, f"/v1/invite/check/{user['address'].lower()}")
        ok = bool(d.get("has_access"))
        self.access[user["id"]] = ok
        return ok

    async def state(self, user) -> AccountState:
        va = self.va(user)
        if va["status"] != "ready" and user["id"] not in self.access:
            try:
                await self.has_access(user)
            except Exception:
                pass
        until = (va.get("meta") or {}).get("signer_expires") or 0
        if va["status"] == "ready" and until and until < time.time() + 86400:
            db.update_venue_account(user["id"], self.id, status="funded")   # renew the key
            self._traders.pop(user["id"], None)
        pf = await R.get(self.http, "/v1/portfolio/details", {"account": user["address"].lower()})
        s = pf.get("summary") or {}
        live = [p for p in pf.get("positions") or [] if _f(p.get("size"))]
        if not _f(s.get("usdc_balance")) and not _f(s.get("total_account_value")) and not live:
            return AccountState(self.id, False)
        src: R.RisexMarket = self.hub.ex["risex"]
        out = []
        for p in live:
            m = src.by_id.get(int(p["market_id"]))
            if not m:
                continue
            sym = src._sym(m)
            key = self.hub.by_symbol.get(("risex", sym))
            if not key:
                continue
            cross = int(p.get("margin_mode") or 0) == 0
            out.append(Position(
                self.id, key, sym, _f(p["size"]), _f(p.get("avg_entry_price")),
                _f(p.get("mark_price")) or None, _f(p.get("leverage")) or None,
                _f(p.get("liquidation_price")) or None,
                margin=_f(p.get("initial_margin_requirement")) or None,
                margin_mode="cross" if cross else "isolated"))
        return AccountState(self.id, True, _f(s.get("total_account_value")),
                            max(0.0, _f(s.get("free_collateral"))), out)

    # ---- onboarding ---------------------------------------------------------
    async def onboard(self, job, user):
        await self._ensure_access(job, user)
        addr = user["address"]
        dom, _ = await self.venue.config()
        signer, secret = R.Signer.new()
        st = await R.get(self.http, f"/v1/nonce-state/{addr.lower()}")
        anchor, bit = int(st["nonce_anchor"]) + 1, 0  # fresh anchor: nothing can collide
        expires = int(time.time()) + R.SIGNER_DAYS * 86400
        msg = "Anyliquid trading key"
        td = R.register_signer_td(dom, addr, signer.address, msg, expires, anchor, bit)
        res = await job.ask({"kind": "sign", "requests": [
            {"id": "risex_signer", "kind": "typed_data", "typed_data": td,
             "label": "Allow trading on RISEx (cannot withdraw)"}]})
        sig = res.get("risex_signer")
        if not sig:
            raise DepositFailed("missing signature for RISEx")
        got = R.recover(td, sig)
        if got.lower() != addr.lower():
            raise DepositFailed(f"signature is from {got}, expected {addr}")
        ver = signer.sign(R.verify_signer_td(dom, addr, anchor, bit))
        try:
            await R.post(self.http, "/v1/auth/register-signer", {
                "account": addr, "signer": signer.address, "message": msg, "expiration": str(expires),
                "nonce_anchor": str(anchor), "nonce_bitmap_index": bit, "label": "Anyliquid",
                "account_signature": "0x" + sig.removeprefix("0x"),
                "signer_signature": "0x" + ver.signature.hex().removeprefix("0x")})
        except R.RisexHTTPError as e:
            raise DepositFailed(f"RISEx didn't accept the trading key: {e.message}")
        for _ in range(30):
            d = await R.get(self.http, "/v1/auth/session-key-status",
                            {"account": addr, "signer": signer.address})
            if int(d.get("status") or 0) == 1:
                break
            await asyncio.sleep(1)
        else:
            raise DepositFailed("RISEx hasn't activated the trading key yet; try again in a minute")
        va = self.va(user)
        db.update_venue_account(user["id"], self.id, agent_address=signer.address,
                                agent_key_enc=encrypt(secret),
                                meta={**va["meta"], "signer_expires": expires}, status="ready")
        self._traders.pop(user["id"], None)

    async def _ensure_access(self, job, user) -> None:
        addr = user["address"].lower()
        error = None
        house = self.house_invite
        for attempt in range(INVITE_TRIES + (1 if house else 0)):
            if await self.has_access(user):
                return
            ours = bool(house) and attempt == 0          # first our own code, silently
            res = {"invite_code": house} if ours else \
                await job.ask({"kind": "input", "id": "invite_code", "label": "RISEx invite code",
                                     "message": "RISEx is invite-only for now. Enter an invite code from "
                                                "a trader already on RISEx, then confirm it with your "
                                                "wallet. It unlocks this account once; no money has "
                                                "moved yet. By continuing you accept RISEx's terms "
                                                "(rise.trade).",
                                     "placeholder": "Invite code", "error": error})
            code = str(res.get("invite_code") or "").strip()
            if not code:
                raise DepositFailed("RISEx needs an invite code to trade")
            sig = (await job.ask({"kind": "sign", "requests": [
                {"id": "risex_invite", "kind": "message", "message": R.INVITE_MESSAGE.format(code=code),
                 "label": "Join RISEx" if ours else "Confirm the RISEx invite code"}]})).get("risex_invite")
            if not sig:
                raise DepositFailed("invite code not confirmed in your wallet")
            r = await self.http.post(f"{settings.risex_web}/api/invite-verify", headers=R.UA,
                                     json={"slug": code, "address": addr, "signature": sig})
            if r.status_code >= 400:
                try:
                    e = r.json().get("error") or {}
                except Exception:
                    e = {}
                kind = e.get("code") if isinstance(e, dict) else None
                if kind != "AlreadyExists":
                    if ours:                     # our code stopped working: fall back to asking
                        log.error("risex: our invite code was refused (%s): %s", r.status_code, r.text[:200])
                        continue
                    error = ("That invite code doesn't exist." if kind == "NotFound" else
                             "That invite code can't be used anymore." if kind == "InvalidArgument" else
                             f"RISEx didn't accept that code ({(e or {}).get('message') or r.status_code}).")
                    continue
            for _ in range(30):
                if await self.has_access(user):
                    return
                await asyncio.sleep(2)
            raise DepositFailed("RISEx accepted the invite code but hasn't turned on access yet. "
                                "Try again in a minute; the code is already applied.")
        raise DepositFailed(error or "RISEx needs an invite code to trade")

    # ---- deposit --------------------------------------------------------------
    async def _deposit_address(self, user) -> str:
        addr = user["address"].lower()
        r = await self.http.post(f"{settings.risex_web}/api/bridge/address", headers=R.UA, json={
            "srcEid": R.ARB_EID, "dstEid": R.RISE_EID, "srcAddr": addr, "dstAddr": addr,
            "dappId": R.EXCHANGE_DAPP, "direction": "deposit"})
        if r.status_code >= 400:
            raise DepositFailed(f"RISEx didn't give a deposit address ({r.status_code})")
        dep = str(r.json().get("address") or "")
        if len(dep) != 42 or not dep.startswith("0x"):
            raise DepositFailed("RISEx returned an invalid deposit address")
        va = self.va(user)
        known = (va.get("meta") or {}).get("deposit_address")
        if known and known.lower() != dep.lower():
            raise DepositFailed("RISEx's deposit address for this wallet changed; deposits are "
                                "paused until it's checked")
        if not known:
            db.update_venue_account(user["id"], self.id, meta={**va["meta"], "deposit_address": dep})
        return dep

    async def deposit(self, job, user, q, ctx: FundCtx):
        if q["deposit"] < R.MIN_DEPOSIT - 1e-6:
            raise DepositFailed(f"RISEx deposits start at ${R.MIN_DEPOSIT:.0f}")
        dep = await self._deposit_address(user)
        txs = [rails.erc20_transfer(ARB_USDC, dep, q["deposit"])]
        ctx.note(recipient=dep, risex_deposit_address=dep)
        await self.send_usdc(job, user, q, txs, f"Move ${q['deposit']:,.2f} to RISEx", ctx)
        await self.wait_credit(user, ctx, timeout_s=600)

    # ---- withdraw ---------------------------------------------------------
    async def withdraw(self, job, user, amount, ctx: FundCtx):
        addr = user["address"]
        st = await self.state(user)
        amt = min(amount, st.free)
        _, addrs = await self.venue.config()
        cm = addrs["collateral_manager"]
        units = int(amt * 1e6)
        fee_units, _lz = await _sel_call(
            R.GLOBAL_WITHDRAW, "quote(address,uint256,uint32,address,address)",
            ["address", "uint256", "uint32", "address", "address"],
            [R.USDC, units, R.ARB_EID, addr, addr], ["uint256", "(uint256,uint256)"])
        if units <= fee_units + 1_000_000:
            raise DepositFailed(f"${st.free:,.2f} free on RISEx: too little to move "
                                f"(RISEx charges ${fee_units / 1e6:,.2f} per withdrawal)")
        dom_raw = await _sel_call(cm, "eip712Domain()", [], [],
                                  ["bytes1", "string", "string", "uint256", "address", "bytes32", "uint256[]"])
        dom = {"name": dom_raw[1], "version": dom_raw[2], "chainId": int(dom_raw[3]),
               "verifyingContract": dom_raw[4]}
        if dom["chainId"] != R.CHAIN_ID or dom["verifyingContract"].lower() != cm.lower():
            raise DepositFailed("RISEx's withdraw contract looks different; withdrawals are paused")
        (nonce,) = await _sel_call(cm, "nonces(address)", ["address"], [addr], ["uint256"])
        deadline = int(time.time()) + 3600
        td = R.withdraw_td(dom, addr, units, fee_units, nonce, deadline, addr)
        res = await job.ask({"kind": "sign", "requests": [
            {"id": "risex_withdraw", "kind": "typed_data", "typed_data": td,
             "label": f"Withdraw {units / 1e6:,.2f} USDC from RISEx to your cash"}]})
        sig = res.get("risex_withdraw")
        if not sig or R.recover(td, sig).lower() != addr.lower():
            raise DepositFailed("withdrawal not signed by your wallet")
        b = bytes.fromhex(sig.removeprefix("0x"))
        sig = "0x" + b[:64].hex() + format(b[64] if b[64] >= 27 else b[64] + 27, "02x")
        rid = f"withdraw-{secrets.token_hex(8)}"
        r = await self.http.post(f"{settings.risex_web}/api/bridge/withdraw", headers=R.UA, json={
            "srcEid": R.RISE_EID, "dstEid": R.ARB_EID, "token": R.USDC, "sender": addr,
            "receiver": addr, "amount": str(units), "dappId": 0, "clientRequestId": rid,
            "permit": {"type": 2, "target": cm, "deadline": str(deadline), "nonce": str(nonce),
                       "signature": sig}})
        if r.status_code >= 400:
            raise DepositFailed(f"RISEx refused the withdrawal: {r.text[:200]}")
        job_id = (r.json() or {}).get("jobId")
        ctx.receive = (units - fee_units) / 1e6
        ctx.sent(risex_withdraw_job=job_id, receive=ctx.receive, risex_fee=fee_units / 1e6)
        t0 = time.time()
        await self.wait_cash(user, ctx, timeout_s=900)
        return f"${ctx.receive:,.2f} back in your cash ({time.time() - t0:.0f}s)"
