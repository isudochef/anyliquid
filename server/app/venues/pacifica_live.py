"""Pacifica live driver (Solana).

Rail, two hops:
  1. Relay intent: Arbitrum USDC (user's EVM wallet) -> USDC in the user's own
     Solana wallet (seconds, ~0.1%). Relay cannot top up SOL on this route.
  2. Pacifica deposit instruction, signed by the user's Solana wallet. The app
     pays the Solana fee by co-signing as fee payer (SOLANA_FEE_PAYER_KEY), so
     the user never needs SOL. Without a sponsor key the user pays (~0.000005 SOL).
Instruction layout from the official SDK (pacifica-fi/python-sdk rest/deposit.py):
  data = sha256("global:deposit")[:8] + u64_le(amount * 1e6), min $10.

Onboarding: the user's Solana wallet signs `bind_agent_wallet` once (ed25519 over
Pacifica's canonical sorted JSON; checked against the live API 2026-11-15, bind
accepted for a fresh wallet, wrong signer rejected). The server-held agent
keypair then signs orders via ccxt (account = owner, agent_wallet = agent).

Caveats (see README): Pacifica is closed beta, and its docs list `agent_wallet`
on the withdraw endpoint, so a bound agent may be able to withdraw (to the
owner's own account). Live trading is gated behind PACIFICA_LIVE.
"""

import asyncio
import base64
import hashlib
import struct
import logging
import math
import time

import base58
import ccxt.async_support as ccxt
import httpx
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import Transaction

from ..auth import decrypt, encrypt
from ..config import settings
from ..db import db
from .base import AccountState, Fill, Position
from .driver import DepositFailed, FundCtx, VenueDriver

log = logging.getLogger("pacifica")
API = "https://api.pacifica.fi/api/v1"
PROGRAM_ID = Pubkey.from_string("PCFA5iYgmqK6MqPhWNKg7Yv7auX7VZ4Cx7T1eJyrAMH")
CENTRAL_STATE = Pubkey.from_string("9Gdmhq4Gv1LnNMp7aiS1HSVd7pNnXNMsbuXALCQRmGjY")
VAULT = Pubkey.from_string("72R843XwZxqWhsJceARQQTTbYtWy6Zw9et2YV4FpRHTa")
USDC_MINT = Pubkey.from_string("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
TOKEN_PROGRAM = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
# verified against real Pacifica deposit txs on mainnet (2026-11-15)
ATA_PROGRAM = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
SYSTEM_PROGRAM = Pubkey.from_string("11111111111111111111111111111111")
EVENT_AUTHORITY = Pubkey.find_program_address([b"__event_authority"], PROGRAM_ID)[0]
BIND_EXPIRY_MS = 30_000
_canon = ccxt.pacifica()   # only for prepare_message: byte-identical to ccxt's signer


def ata(owner: Pubkey) -> Pubkey:
    return Pubkey.find_program_address([bytes(owner), bytes(TOKEN_PROGRAM), bytes(USDC_MINT)],
                                       ATA_PROGRAM)[0]


def deposit_instruction(owner: Pubkey, amount: float) -> Instruction:
    data = hashlib.sha256(b"global:deposit").digest()[:8] + struct.pack("<Q", int(round(amount * 1e6)))
    keys = [AccountMeta(owner, True, True), AccountMeta(ata(owner), False, True),
            AccountMeta(CENTRAL_STATE, False, True), AccountMeta(VAULT, False, True),
            AccountMeta(TOKEN_PROGRAM, False, False), AccountMeta(ATA_PROGRAM, False, False),
            AccountMeta(USDC_MINT, False, False), AccountMeta(SYSTEM_PROGRAM, False, False),
            AccountMeta(EVENT_AUTHORITY, False, False), AccountMeta(PROGRAM_ID, False, False)]
    return Instruction(PROGRAM_ID, data, keys)


def fee_payer() -> Keypair | None:
    k = settings.solana_fee_payer_key
    return Keypair.from_base58_string(k) if k else None


async def _rpc(method: str, params: list):
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(settings.solana_rpc, json={"jsonrpc": "2.0", "id": 1,
                                                    "method": method, "params": params})
    d = r.json()
    if "error" in d:
        e = d["error"]
        data = e.get("data") or {}
        why = data.get("err") if isinstance(data, dict) else None
        logs = [l for l in (data.get("logs") or []) if "rror" in l or "failed" in l] if isinstance(data, dict) else []
        log.warning("solana %s failed: %s %s %s", method, e.get("message"), why, logs[-3:])
        raise DepositFailed(f"solana {method}: {e.get('message', e)}"
                            + (f" ({why})" if why else "") + (f" {logs[-1]}" if logs else ""))
    return d["result"]


async def usdc_balance(owner: Pubkey) -> float:
    try:
        r = await _rpc("getTokenAccountBalance", [str(ata(owner))])
        return float(r["value"]["uiAmount"] or 0)
    except DepositFailed:
        return 0.0   # ATA not created yet


async def build_deposit_tx(owner: Pubkey, amount: float) -> tuple[str, str]:
    """Unsigned tx (base64) + blockhash. Fee payer = sponsor if configured."""
    return await build_sponsored_tx(owner, [deposit_instruction(owner, amount)])


async def finish_and_send(signed_b64: str, owner: Pubkey, blockhash: str,
                          what: str = "Pacifica deposit", on_sent=None) -> str:
    """Add the sponsor's fee-payer signature (if any), check the user's, broadcast.
    on_sent(signature) runs as soon as the network has accepted it, before it confirms."""
    tx = Transaction.from_bytes(base64.b64decode(signed_b64))
    payer = fee_payer()
    if payer:
        tx.partial_sign([payer], Hash.from_string(blockhash))
    keys = tx.message.account_keys
    user_sig = tx.signatures[keys.index(owner)]
    if user_sig == Signature.default():
        raise DepositFailed("wallet did not sign the deposit")
    sig = await _rpc("sendTransaction", [base64.b64encode(bytes(tx)).decode(),
                                         {"encoding": "base64", "preflightCommitment": "confirmed"}])
    if on_sent:
        on_sent(sig)
    for _ in range(40):
        await asyncio.sleep(1)
        st = (await _rpc("getSignatureStatuses", [[sig]]))["value"][0]
        if st and st.get("err"):
            raise DepositFailed(f"{what} failed on-chain: {st['err']}")
        if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
            return sig
    raise DepositFailed(f"{what} not confirmed in 40s")


BLOCKHASH_TRIES = 3


async def sign_and_send(job, owner: Pubkey, req_id: str, label: str, build, what: str, on_sent=None):
    """Build a transaction, have the user sign it, broadcast it. Returns (signature,
    whatever build() returned third).

    A Solana transaction is only valid for about a minute after it is built (its
    recent blockhash expires). If signing took longer than that, say because the
    app was in the background, the network answers BlockhashNotFound: build a
    fresh transaction and ask again instead of failing the transfer."""
    for attempt in range(BLOCKHASH_TRIES):
        tx_b64, bh, extra = await build()
        res = await job.ask({"kind": "sign", "requests": [{
            "id": req_id, "kind": "solana_transaction", "transaction_b64": tx_b64, "label": label}]})
        try:
            return await finish_and_send(res[req_id], owner, bh, what,
                                         on_sent and (lambda sig: on_sent(sig, extra))), extra
        except DepositFailed as e:
            if "lockhash" not in str(e) or attempt == BLOCKHASH_TRIES - 1:
                raise
            log.info("%s: blockhash expired before it was signed, rebuilding (try %d)", what, attempt + 2)


SOL_FLOOR = 0.0025          # covers rent for any account a first deposit / exit may create
SOL_DRIP = 0.003


async def sol_balance(owner: Pubkey) -> float:
    return (await _rpc("getBalance", [str(owner)]))["value"] / 1e9


async def ensure_sol(owner: Pubkey) -> str | None:
    """One-time top-up from the sponsor so the user's Solana wallet can cover
    rent if a program creates an account for it (~$0.20, once per user)."""
    if await sol_balance(owner) >= SOL_FLOOR:
        return None
    payer = fee_payer()
    if not payer:
        raise DepositFailed("no Solana sponsor configured to pay network fees")
    from solders.system_program import TransferParams, transfer
    bh = (await _rpc("getLatestBlockhash", [{"commitment": "finalized"}]))["value"]["blockhash"]
    ix = transfer(TransferParams(from_pubkey=payer.pubkey(), to_pubkey=owner,
                                 lamports=int(SOL_DRIP * 1e9)))
    tx = Transaction.new_signed_with_payer([ix], payer.pubkey(), [payer], Hash.from_string(bh))
    sig = await _rpc("sendTransaction", [base64.b64encode(bytes(tx)).decode(),
                                         {"encoding": "base64", "preflightCommitment": "confirmed"}])
    for _ in range(40):
        await asyncio.sleep(1)
        st = (await _rpc("getSignatureStatuses", [[sig]]))["value"][0]
        if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
            return sig
    raise DepositFailed("SOL top-up not confirmed in 40s")


def _ix_from_relay(d: dict) -> Instruction:
    return Instruction(Pubkey.from_string(d["programId"]), bytes.fromhex(d["data"]),
                       [AccountMeta(Pubkey.from_string(k["pubkey"]), k["isSigner"], k["isWritable"])
                        for k in d["keys"]])


async def build_sponsored_tx(owner: Pubkey, ixs: list[Instruction]) -> tuple[str, str]:
    """Unsigned legacy tx (base64) + blockhash, fee payer = sponsor if configured."""
    bh = (await _rpc("getLatestBlockhash", [{"commitment": "finalized"}]))["value"]["blockhash"]
    payer = fee_payer()
    msg = Message.new_with_blockhash(ixs, payer.pubkey() if payer else owner, Hash.from_string(bh))
    return base64.b64encode(bytes(Transaction.new_unsigned(msg))).decode(), bh


async def relay_exit_quote(owner: str, evm_user: str, units: int) -> dict:
    """Relay: USDC in the user's Solana wallet -> USDC in their Arbitrum cash."""
    from ..config import ARB_USDC, ARBITRUM_CHAIN_ID
    body = {"user": owner, "recipient": evm_user, "refundTo": owner,
            "originChainId": 792703809, "destinationChainId": ARBITRUM_CHAIN_ID,
            "originCurrency": str(USDC_MINT), "destinationCurrency": ARB_USDC,
            "amount": str(units), "tradeType": "EXACT_INPUT"}
    headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
    async with httpx.AsyncClient(timeout=20) as c:
        d = (await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)).json()
    if "steps" not in d:
        raise DepositFailed(f"relay quote Solana -> cash: {d.get('message', d)}")
    return d


def bind_message(agent_pub: str) -> tuple[dict, str]:
    header = {"timestamp": int(time.time() * 1000), "expiry_window": BIND_EXPIRY_MS,
              "type": "bind_agent_wallet"}
    return header, _canon.prepare_message(header, {"agent_wallet": agent_pub})


RATE_LIMIT_WAITS_S = (1.5, 3, 6)      # Pacifica answers 429 when one IP asks too fast: wait and ask again


async def api_get(path: str, account: str):
    async with httpx.AsyncClient(timeout=15) as c:
        for wait in (*RATE_LIMIT_WAITS_S, None):
            r = await c.get(f"{API}/{path}", params={"account": account})
            if r.status_code != 429 or wait is None:
                break
            await asyncio.sleep(wait)
    return r.json()


async def unhurried(call):
    """Run a signed Pacifica call (a coroutine factory), retrying when it is
    rate-limited. A 429 means the request was turned away before the exchange
    looked at it, so sending it again cannot place an order twice."""
    for wait in (*RATE_LIMIT_WAITS_S, None):
        try:
            return await call()
        except ccxt.BaseError as e:
            limited = isinstance(e, (ccxt.RateLimitExceeded, ccxt.DDoSProtection)) or " 429 " in f" {e} "
            if not limited or wait is None:
                raise
            log.info("pacifica rate limit, retrying in %ss: %s", wait, str(e)[:120])
            await asyncio.sleep(wait)


class PacificaTrader:
    def __init__(self, hub, owner: str, agent_secret_b58: str):
        agent = Keypair.from_base58_string(agent_secret_b58)
        src = hub.ex["pacifica"]
        self.hub = hub
        self.owner = owner
        self.ex = ccxt.pacifica({
            "privateKey": agent_secret_b58, "walletAddress": owner, "enableRateLimit": True,
            "options": {"defaultType": "swap", "agentAddress": str(agent.pubkey()),
                        # never approve/attach ccxt's own builder code
                        "builderFee": False, "approvedBuilderFee": True,
                        "defaultSlippage": str(settings.max_slippage * 100)}})
        self.ex.set_markets(src.markets, src.currencies)

    async def close(self):
        await self.ex.close()

    async def _qty(self, native: str) -> float:
        d = await api_get("positions", self.owner)
        for p in d.get("data") or []:
            if p.get("symbol") == native:
                amt = float(p.get("amount") or 0)
                return amt if p.get("side") == "bid" else -amt
        return 0.0

    async def _fills(self, order_id: str) -> tuple[float, float, float] | None:
        """(qty, vwap, fee) of one order from the account's trade history."""
        d = await api_get("trades/history", self.owner)
        rows = [t for t in d.get("data") or [] if str(t.get("order_id")) == str(order_id)]
        if not rows:
            return None
        qty = sum(float(t["amount"]) for t in rows)
        px = sum(float(t["amount"]) * float(t["price"]) for t in rows) / qty if qty else 0
        return qty, px, sum(float(t.get("fee") or 0) for t in rows)

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool) -> Fill:
        vm = self.hub.market(asset, "pacifica")
        try:
            if not reduce_only:
                await unhurried(lambda: self.ex.set_leverage(int(leverage), vm.symbol))
            amount = float(self.ex.amount_to_precision(vm.symbol, qty))
            before = await self._qty(vm.native)
            o = await unhurried(lambda: self.ex.create_order(
                vm.symbol, "market", side, amount, None, {"reduceOnly": True} if reduce_only else {}))
            oid = str(o.get("id"))
            fill = None
            for _ in range(16):            # response is just {order_id}: read the fills back
                await asyncio.sleep(0.5)
                fill = await self._fills(oid)
                if fill:
                    break
            if fill:
                q, px, fee = fill
                return Fill(True, q, px, fee, 0.0, ref=oid, raw=o.get("info"))
            filled = abs(await self._qty(vm.native) - before)      # fallback: position delta
            px = vm.mark or 0
            return Fill(filled > 0, filled, px, filled * px * 4e-4, 0.0, ref=oid,
                        error=None if filled else "fill not confirmed", raw=o.get("info"))
        except ccxt.BaseError as e:
            msg = str(e)
            if "Beta access" in msg or "beta" in msg.lower():
                msg = ("Pacifica is invite-only: redeem a beta code at app.pacifica.fi "
                       "with your wallet first")
            return Fill(False, error=msg)

    async def withdraw(self, amount: float) -> None:
        await self.ex.withdraw("USDC", amount, self.owner)

    async def fills_since(self, asset: str, since: float) -> list[dict]:
        """Fills on this market since `since` (unix s), for closes made outside the
        app (TP/SL, liquidation): [{side buy|sell, size, px, fee, ref, t}]."""
        vm = self.hub.market(asset, "pacifica")
        sym = self.ex.market(vm.symbol)["id"]
        d = await api_get("trades/history", self.owner)
        out = []
        for t in d.get("data") or []:
            ts = float(t.get("created_at") or 0) / 1000
            if t.get("symbol") != sym or ts < since:
                continue
            s = str(t.get("side") or "").lower()       # bid/ask, or open_long / close_short ...
            side = "buy" if s in ("bid", "buy", "open_long", "close_short") else \
                   "sell" if s in ("ask", "sell", "close_long", "open_short") else None
            if side:
                out.append({"side": side, "size": float(t["amount"]), "px": float(t["price"]),
                            "fee": float(t.get("fee") or 0), "ref": str(t.get("order_id")), "t": ts})
        return out

    # ---- TP/SL (see app/tpsl.py) ------------------------------------------
    async def set_tpsl(self, asset: str, long: bool, qty: float, tp: float | None,
                       sl: float | None) -> dict:
        """Position TP/SL (POST /positions/tpsl): no amount = the full position,
        no limit price = market when triggered, on the mark price. `side` is the
        CLOSING side (Pacifica's SDK example: a BTC long sends "ask").
        Signed with the agent key via ccxt's own signer, built by hand because
        ccxt can't put trigger_price_type in the signed payload."""
        vm = self.hub.market(asset, "pacifica")
        await self.ex.initialize_client()
        payload: dict = {"symbol": self.ex.market(vm.symbol)["id"], "side": "ask" if long else "bid"}
        for key, px in (("take_profit", tp), ("stop_loss", sl)):
            if px:
                payload[key] = {"stop_price": self.ex.price_to_precision(vm.symbol, px),
                                "trigger_price_type": "mark_price"}
        res = await self.ex.privatePostPositionsTpsl(
            self.ex.post_action_request("set_position_tpsl", payload, {}))
        if not (isinstance(res, dict) and res.get("success")):
            raise RuntimeError(f"Pacifica TP/SL: {res}")
        return {}

    async def clear_tpsl(self, asset: str, refs: dict | None = None) -> None:
        """Cancel every stop / take-profit order on this market (ours or leftovers)."""
        vm = self.hub.market(asset, "pacifica")
        sym = self.ex.market(vm.symbol)["id"]
        d = await api_get("orders", self.owner)
        for o in d.get("data") or []:
            kind = str(o.get("order_type") or "")
            if o.get("symbol") == sym and ("stop" in kind or "take_profit" in kind or o.get("stop_price")):
                await self.ex.cancel_order(str(o["order_id"]), vm.symbol, {"stop": True})


class PacificaDriver(VenueDriver):
    id = "pacifica"
    deposit_uses_parked = True       # deposit() takes USDC already in the Solana wallet

    def _owner(self, user) -> str:
        if not user.get("solana_address"):
            raise DepositFailed("no Solana wallet linked to this account yet")
        return user["solana_address"]

    def _make_trader(self, user):
        return PacificaTrader(self.hub, self._owner(user), decrypt(self.va(user)["agent_key_enc"]))

    async def state(self, user) -> AccountState:
        if not user.get("solana_address"):
            return AccountState("pacifica", False, error="no Solana wallet")
        owner = user["solana_address"]
        acct, pos, sets = await asyncio.gather(api_get("account", owner), api_get("positions", owner),
                                               api_get("account/settings", owner))
        lev = {x.get("symbol"): float(x["leverage"]) for x in (sets.get("data") or {}).get("margin_settings", [])
               if isinstance(x, dict) and x.get("leverage")} if isinstance(sets.get("data"), dict) else \
            {x.get("symbol"): float(x["leverage"]) for x in sets.get("data") or [] if x.get("leverage")}
        a = acct.get("data")
        if not acct.get("success") or not a:
            return AccountState("pacifica", False)
        positions = []
        by_native = {vm.native: (k.key, vm) for k in self.hub.assets.values()
                     for vm in k.markets.values() if vm.venue == "pacifica"}
        for p in pos.get("data") or []:
            amt = float(p.get("amount") or 0)
            if not amt:
                continue
            key, vm = by_native.get(p["symbol"], (p["symbol"], None))
            iso = bool(p.get("isolated"))
            positions.append(Position("pacifica", key, p["symbol"],
                                      amt if p.get("side") == "bid" else -amt,
                                      float(p.get("entry_price") or 0), vm.mark if vm else None,
                                      lev.get(p["symbol"]) or (vm.max_leverage if vm else None),
                                      float(p["liquidation_price"]) if p.get("liquidation_price") else None,
                                      margin=float(p["margin"]) if iso and p.get("margin") else None,
                                      margin_mode="isolated" if iso else "cross",
                                      funding=float(p["funding"]) if p.get("funding") is not None else None))
        equity = float(a.get("account_equity") or 0) + float(a.get("pending_balance") or 0)
        return AccountState("pacifica", True, equity, float(a.get("available_to_withdraw") or 0),
                            positions)

    async def onboard(self, job, user):
        owner = self._owner(user)
        agent = Keypair()
        header, msg = bind_message(str(agent.pubkey()))
        res = await job.ask({"kind": "sign", "requests": [{
            "id": "pacifica_bind", "kind": "solana_message",
            "message_b64": base64.b64encode(msg.encode()).decode(),
            "label": "Allow trading on Pacifica"}]})
        sig = base64.b64decode(res["pacifica_bind"])
        if not Signature(sig).verify(Pubkey.from_string(owner), msg.encode()):
            raise DepositFailed("Solana signature does not match your wallet")
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(f"{API}/agent/bind", json={
                "account": owner, "signature": base58.b58encode(sig).decode(),
                "timestamp": header["timestamp"], "expiry_window": header["expiry_window"],
                "agent_wallet": str(agent.pubkey())})
        if not r.json().get("success"):
            raise DepositFailed(f"Pacifica rejected agent binding: {r.text[:200]}")
        db.update_venue_account(user["id"], self.id, status="ready",
                                agent_address=str(agent.pubkey()),
                                agent_key_enc=encrypt(base58.b58encode(bytes(agent)).decode()))
        self._traders.pop(user["id"], None)

    async def parked(self, user, max_age_s: float = 30) -> float:
        """USDC sitting in the user's Solana wallet (cached briefly: the
        portfolio polls every few seconds and the public RPC rate-limits)."""
        if not user.get("solana_address"):
            return 0.0
        cache = self.__dict__.setdefault("_parked", {})
        hit = cache.get(user["id"])
        if hit and time.time() - hit[0] < max_age_s:
            return hit[1]
        try:
            v = await usdc_balance(Pubkey.from_string(self._owner(user)))
        except Exception:                 # RPC hiccup: last value, but never a stale one
            return hit[1] if hit and time.time() - hit[0] < 60 else 0.0
        cache[user["id"]] = (time.time(), v)
        return v

    async def deposit(self, job, user, q, ctx: FundCtx):
        owner = Pubkey.from_string(self._owner(user))
        need = float(q.get("receive") or q["deposit"])
        held = await usdc_balance(owner)
        if held >= max(10.0, need * 0.99):
            # USDC already sitting in the Solana wallet (an earlier attempt that
            # stopped after Relay): deposit that instead of moving more cash
            from .. import cash as _cash
            _cash.release(ctx.reservation_id)
            ctx.reservation_id = None
            ctx.note(reused_solana_usdc=held)
            have = held
        else:
            body = await self.relay_deposit(job, user, q, ctx, recipient=str(owner))
            delivered = float(body["details"]["currencyOut"]["amountFormatted"])
            for _ in range(30):                   # USDC visible in the Solana wallet
                have = await usdc_balance(owner)
                if have - held >= delivered * 0.98:   # Relay may keep a little for the token account
                    break
                await asyncio.sleep(2)
        amount = math.floor(have * 1e6) / 1e6        # everything in the wallet, never more
        if amount < 10:
            raise DepositFailed(f"only ${amount:.2f} is on Solana; Pacifica needs $10. "
                                "It is in your Solana wallet.")
        try:
            drip = await ensure_sol(owner)       # precaution only: the sponsor pays the fee
            if drip:
                ctx.note(sol_drip=drip)
        except Exception as e:
            log.warning("SOL top-up skipped: %s", e)
            ctx.note(sol_drip_error=str(e)[:200])
        async def build():
            return (*await build_deposit_tx(owner, amount), None)
        sig, _ = await sign_and_send(job, owner, "pacifica_deposit", f"Deposit ${amount:,.2f} into Pacifica",
                                     build, "Pacifica deposit")
        self.forget_parked(user)
        ctx.note(solana_deposit_sig=sig, deposited=amount)
        await self.wait_credit(user, ctx, timeout_s=180)

    async def withdraw(self, job, user, amount, ctx: FundCtx):
        """Agent-signed Pacifica withdrawal ($1 fee) to the user's own Solana
        wallet, then one sponsored Solana transaction into Relay, which pays
        USDC into their Arbitrum cash."""
        if not self.onboarded(user):
            raise DepositFailed("Pacifica account not set up in this app")
        owner = Pubkey.from_string(self._owner(user))
        st = await self.state(user)
        amt = int(min(amount, st.free) * 100) / 100
        if amt < 2:
            raise DepositFailed(f"${st.free:,.2f} free on Pacifica: too little to cover its $1 fee")
        before = await usdc_balance(owner)
        try:
            await self.trader(user).withdraw(amt)
        except ccxt.BaseError as e:
            raise DepositFailed(f"Pacifica rejected the withdrawal: {e}")
        ctx.sent(pacifica_withdraw=amt)
        t0 = time.time()
        while True:
            have = await usdc_balance(owner)
            if have - before >= (amt - 1) * 0.99:
                break
            if time.time() - t0 > 300:
                raise DepositFailed("Pacifica hasn't paid out to your Solana wallet yet; it will "
                                    "land there")
            await asyncio.sleep(2)
        ctx.note(pacifica_paid_s=round(time.time() - t0, 1))
        return await self._solana_to_cash(job, user, owner, have, ctx, t0)

    async def withdraw_parked(self, job, user, ctx: FundCtx) -> str:
        """USDC left in the user's Solana wallet (a deposit that stopped after
        Relay) -> their Arbitrum cash. No Pacifica account or fee involved."""
        owner = Pubkey.from_string(self._owner(user))
        have = await usdc_balance(owner)
        if have < 1:
            raise DepositFailed(f"${have:,.2f} USDC in your Solana wallet: too little to move")
        return await self._solana_to_cash(job, user, owner, have, ctx, time.time())

    def forget_parked(self, user) -> None:
        """The Solana wallet's USDC just changed: drop the cached balance so the
        portfolio never counts the same dollars there and in cash/Pacifica."""
        self.__dict__.get("_parked", {}).pop(user["id"], None)

    async def _solana_to_cash(self, job, user, owner: Pubkey, have: float, ctx: FundCtx,
                              t0: float) -> str:
        """Everything in the Solana wallet -> Relay -> Arbitrum cash, one
        sponsored Solana transaction signed by the user."""
        try:
            return await self._solana_to_cash_inner(job, user, owner, have, ctx, t0)
        finally:
            self.forget_parked(user)

    async def _solana_to_cash_inner(self, job, user, owner: Pubkey, have: float, ctx: FundCtx,
                                    t0: float) -> str:
        units = int(have * 1e6)
        ctx.resting(wallet_chain="Solana", wallet_amount=have, solana_usdc=have)
        try:
            await ensure_sol(owner)              # precaution only: the sponsor pays the fee
        except Exception as e:
            log.warning("SOL top-up skipped: %s", e)
        async def build():                       # a fresh Relay quote with each fresh transaction
            q = await relay_exit_quote(str(owner), user["address"], units)
            ixs = [_ix_from_relay(i) for s_ in q["steps"] for it in s_["items"]
                   for i in it["data"]["instructions"]]
            return (*await build_sponsored_tx(owner, ixs), q)

        def broadcast(sig, q):                   # in flight from here: Relay knows how it ends
            ctx.bridging(q["steps"][0].get("requestId"), solana_exit_sig=sig)
            self.forget_parked(user)
        sig, q = await sign_and_send(job, owner, "solana_exit", f"Move {have:,.2f} USDC from Solana to your cash",
                                     build, "Solana transfer to Relay", on_sent=broadcast)
        from .. import cash as _cash
        rid = q["steps"][0].get("requestId")
        t1 = time.time()
        while rid and time.time() - t1 < 300:
            s_ = await _cash.relay_status(rid)
            if s_ == "success":
                break
            if s_ in ("refund", "failure"):
                _cash.update_move(ctx.move_id, "refunded")
                raise DepositFailed("Relay refunded the transfer to your Solana wallet")
            await asyncio.sleep(1.5)
        ctx.receive = float(q["details"]["currencyOut"]["amountFormatted"])
        ctx.note(receive=ctx.receive)
        await self.wait_cash(user, ctx, timeout_s=180)
        return f"${ctx.receive:,.2f} back in your cash ({time.time() - t0:.0f}s)"
