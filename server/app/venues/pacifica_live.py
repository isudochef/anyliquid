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
        raise DepositFailed(f"solana {method}: {d['error'].get('message', d['error'])}")
    return d["result"]


async def usdc_balance(owner: Pubkey) -> float:
    try:
        r = await _rpc("getTokenAccountBalance", [str(ata(owner))])
        return float(r["value"]["uiAmount"] or 0)
    except DepositFailed:
        return 0.0   # ATA not created yet


async def build_deposit_tx(owner: Pubkey, amount: float) -> tuple[str, str]:
    """Unsigned tx (base64) + blockhash. Fee payer = sponsor if configured."""
    bh = (await _rpc("getLatestBlockhash", [{"commitment": "finalized"}]))["value"]["blockhash"]
    payer = fee_payer()
    msg = Message.new_with_blockhash([deposit_instruction(owner, amount)],
                                     payer.pubkey() if payer else owner, Hash.from_string(bh))
    return base64.b64encode(bytes(Transaction.new_unsigned(msg))).decode(), bh


async def finish_and_send(signed_b64: str, owner: Pubkey, blockhash: str) -> str:
    """Add the sponsor's fee-payer signature (if any), check the user's, broadcast."""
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
    for _ in range(40):
        await asyncio.sleep(1)
        st = (await _rpc("getSignatureStatuses", [[sig]]))["value"][0]
        if st and st.get("err"):
            raise DepositFailed(f"Pacifica deposit failed on-chain: {st['err']}")
        if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
            return sig
    raise DepositFailed("Pacifica deposit not confirmed in 40s")


def bind_message(agent_pub: str) -> tuple[dict, str]:
    header = {"timestamp": int(time.time() * 1000), "expiry_window": BIND_EXPIRY_MS,
              "type": "bind_agent_wallet"}
    return header, _canon.prepare_message(header, {"agent_wallet": agent_pub})


async def api_get(path: str, account: str):
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{API}/{path}", params={"account": account})
    return r.json()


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

    async def place(self, asset: str, side: str, qty: float, leverage: float,
                    reduce_only: bool) -> Fill:
        vm = self.hub.market(asset, "pacifica")
        try:
            if not reduce_only:
                await self.ex.set_leverage(int(leverage), vm.symbol)
            amount = float(self.ex.amount_to_precision(vm.symbol, qty))
            before = await self._qty(vm.native)
            o = await self.ex.create_order(vm.symbol, "market", side, amount, None,
                                           {"reduceOnly": True} if reduce_only else {})
            filled = 0.0
            for _ in range(10):            # response is just {order_id}: confirm by position
                await asyncio.sleep(0.5)
                filled = abs(await self._qty(vm.native) - before)
                if filled:
                    break
            px = vm.mark or 0
            return Fill(filled > 0, filled, px, filled * px * 4e-4, 0.0, ref=str(o.get("id")),
                        error=None if filled else "fill not confirmed", raw=o.get("info"))
        except ccxt.BaseError as e:
            msg = str(e)
            if "Beta access" in msg:
                msg = ("Pacifica is invite-only: redeem a beta code at app.pacifica.fi "
                       "with your wallet first")
            return Fill(False, error=msg)


class PacificaDriver(VenueDriver):
    id = "pacifica"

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
        acct, pos = await asyncio.gather(api_get("account", owner), api_get("positions", owner))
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
            positions.append(Position("pacifica", key, p["symbol"],
                                      amt if p.get("side") == "bid" else -amt,
                                      float(p.get("entry_price") or 0), vm.mark if vm else None,
                                      None, float(p["liquidation_price"]) if p.get("liquidation_price") else None))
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

    async def deposit(self, job, user, q, ctx: FundCtx):
        owner = Pubkey.from_string(self._owner(user))
        before = await usdc_balance(owner)
        body = await self.relay_deposit(job, user, q, ctx, recipient=str(owner))
        delivered = float(body["details"]["currencyOut"]["amountFormatted"])
        for _ in range(30):                       # USDC visible in the Solana wallet
            have = await usdc_balance(owner) - before
            if have >= delivered * 0.99:
                break
            await asyncio.sleep(2)
        amount = min(delivered, max(have, 0))
        if amount < 10:
            raise DepositFailed(f"only ${amount:.2f} arrived on Solana; Pacifica needs $10. "
                                "It is in your Solana wallet.")
        tx_b64, bh = await build_deposit_tx(owner, amount)
        res = await job.ask({"kind": "sign", "requests": [{
            "id": "pacifica_deposit", "kind": "solana_transaction", "transaction_b64": tx_b64,
            "label": f"Deposit ${amount:,.2f} into Pacifica"}]})
        sig = await finish_and_send(res["pacifica_deposit"], owner, bh)
        ctx.note(solana_deposit_sig=sig, deposited=amount)
        await self.wait_credit(user, ctx, timeout_s=180)
