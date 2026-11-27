"""Gasless deposits: the user signs, our relayer pays the ETH.

Every cash move that would need gas is USDC leaving the user's Arbitrum
wallet, and every one of them has one of two shapes:
    approve(target, amount) + target.call(data)    Relay, Aster
    transfer(target, amount)                       Lighter's first deposit
So instead of the wallet sending those transactions, it signs one EIP-3009
`ReceiveWithAuthorization` for USDC and the relayer submits it to our
GaslessDeposit contract (contracts/src/GaslessDeposit.sol), which pulls
amount + fee, makes the same deposit, and pays the fee, all in one transaction.

The authorization's nonce is a hash of the deposit itself, so the relayer
cannot change where the money goes: a different target or calldata gives a
different nonce and USDC rejects the signature.

The fee is the gas cost at the latest block, with no markup, and it is trued
up: after each deposit the exact cost from the receipt is recorded, and any
difference from what was charged is added to or taken off the user's next
fee (table gas_fees). Over all their deposits a user pays exactly their gas.
"""

import asyncio
import logging
import time
from dataclasses import dataclass

import httpx
from eth_abi import decode, encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

from .config import ARB_USDC, ARBITRUM_CHAIN_ID, settings

log = logging.getLogger(__name__)

APPROVE, TRANSFER = "0x095ea7b3", "0xa9059cbb"
DEPOSIT_TYPEHASH = keccak(text="GaslessDeposit(address from,uint256 amount,uint256 fee,address target,bytes data)")
# deposit(address,uint256,uint256,address,bytes,uint256,uint8,bytes32,bytes32)
DEPOSIT_SIG = "deposit(address,uint256,uint256,address,bytes,uint256,uint8,bytes32,bytes32)"
DEPOSIT_SELECTOR = keccak(text=DEPOSIT_SIG)[:4]
USDC_DOMAIN = {"name": "USD Coin", "version": "2", "chainId": ARBITRUM_CHAIN_ID,
               "verifyingContract": ARB_USDC}       # read from the contract, 2026-11-20
AUTH_TYPES = {
    "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                     {"name": "chainId", "type": "uint256"},
                     {"name": "verifyingContract", "type": "address"}],
    "ReceiveWithAuthorization": [
        {"name": "from", "type": "address"}, {"name": "to", "type": "address"},
        {"name": "value", "type": "uint256"}, {"name": "validAfter", "type": "uint256"},
        {"name": "validBefore", "type": "uint256"}, {"name": "nonce", "type": "bytes32"}],
}
SIGN_WINDOW_S = 900            # authorization expires 15 min after it is requested
RELAYER_MIN_ETH = 0.0005       # refuse to start a deposit the relayer can't pay for


class GaslessError(Exception):
    pass


def enabled() -> bool:
    return bool(settings.live and settings.gasless_forwarder and settings.relayer_key)


# ---- intent ----------------------------------------------------------------
def _word_addr(hexdata: str, i: int) -> str:
    return to_checksum_address("0x" + hexdata[8 + 64 * i + 24: 8 + 64 * (i + 1)])


def _word_int(hexdata: str, i: int) -> int:
    return int(hexdata[8 + 64 * i: 8 + 64 * (i + 1)], 16)


def intent_from_txs(txs: list[dict]) -> tuple[str, bytes, int]:
    """(target, calldata, amount in USDC units) from a venue's deposit txs."""
    norm = [(t["to"].lower(), t["data"].removeprefix("0x"), int(t.get("value") or 0), t["chainId"])
            for t in txs]
    if any(v != 0 or c != ARBITRUM_CHAIN_ID for _, _, v, c in norm):
        raise GaslessError("deposit sends ETH or uses another chain")
    usdc = ARB_USDC.lower()
    if len(norm) == 1 and norm[0][0] == usdc and norm[0][1].startswith(TRANSFER[2:]):
        d = norm[0][1]
        return _word_addr(d, 0), b"", _word_int(d, 1)
    if len(norm) == 2 and norm[0][0] == usdc and norm[0][1].startswith(APPROVE[2:]):
        a, (target, data, _, _) = norm[0][1], norm[1]
        spender = _word_addr(a, 0)
        if spender.lower() != target or target == usdc:
            raise GaslessError("approval and deposit call disagree")
        return spender, bytes.fromhex(data), _word_int(a, 1)
    raise GaslessError("unsupported deposit shape")


def intent_nonce(forwarder: str, user: str, amount: int, fee: int, target: str, data: bytes) -> bytes:
    return keccak(encode(
        ["bytes32", "uint256", "address", "address", "uint256", "uint256", "address", "bytes32"],
        [DEPOSIT_TYPEHASH, ARBITRUM_CHAIN_ID, forwarder, user, amount, fee, target, keccak(data)]))


def authorization(user: str, amount: int, fee: int, target: str, data: bytes,
                  valid_before: int) -> dict:
    """EIP-712 typed data the user's wallet signs (USDC's own domain)."""
    nonce = intent_nonce(settings.gasless_forwarder, user, amount, fee, target, data)
    return {"domain": USDC_DOMAIN, "types": AUTH_TYPES, "primaryType": "ReceiveWithAuthorization",
            "message": {"from": to_checksum_address(user),
                        "to": to_checksum_address(settings.gasless_forwarder),
                        "value": amount + fee, "validAfter": 0, "validBefore": valid_before,
                        "nonce": "0x" + nonce.hex()}}


def recover(td: dict, signature: str) -> str:
    return Account.recover_message(encode_typed_data(full_message=td), signature=signature)


def deposit_calldata(user: str, amount: int, fee: int, target: str, data: bytes,
                     valid_before: int, signature: str) -> str:
    sig = bytes.fromhex(signature.removeprefix("0x"))
    r, s, v = sig[:32], sig[32:64], sig[64]
    if v < 27:
        v += 27
    args = encode(["address", "uint256", "uint256", "address", "bytes", "uint256", "uint8", "bytes32", "bytes32"],
                  [user, amount, fee, target, data, valid_before, v, r, s])
    return "0x" + (DEPOSIT_SELECTOR + args).hex()


# ---- chain -----------------------------------------------------------------
_http: httpx.AsyncClient | None = None


async def rpc(method: str, params: list):
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=15)
    r = (await _http.post(settings.arbitrum_rpc,
                          json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})).json()
    if "error" in r:
        raise GaslessError(f"{method}: {r['error'].get('message', r['error'])}")
    return r["result"]


# ---- fee: priced from the latest block --------------------------------------
# An Arbitrum tx costs (L2 execution gas + L1 data gas) x the block's base fee.
# - base fee and L1 data gas: polled from the latest block every GAS_POLL_S.
#   NodeInterface.gasEstimateL1Component prices the L1 part for the exact
#   calldata at the current L1 price, in L2 gas units.
# - L2 execution gas: what the forwarder actually used (receipt gasUsed minus
#   gasUsedForL1), per deposit shape, updated from every deposit.
# At signing time the fee is re-priced for the deposit's real calldata at the
# newest block, plus whatever is carried from earlier deposits.
NODE_INTERFACE = "0x00000000000000000000000000000000000000C8"
_L1_SELECTOR = keccak(text="gasEstimateL1Component(address,bool,bytes)")[:4]
GAS_POLL_S = 2
GAS_STALE_S = 15
_l2_units = {"call": 167_953.0,      # Aster depositFor, Arbitrum One 2026-11-20
             "transfer": 145_000.0}  # scaled from the fork run (133k vs 154k for a call)


@dataclass
class GasNow:
    block: int
    base_fee: int                 # wei per gas, latest block
    l1_units: dict[str, int]      # L1 data cost of a typical deposit, per shape
    ts: float


_gas: GasNow | None = None


def _shape(data: bytes) -> str:
    return "call" if data else "transfer"


def _sample_calldata(shape: str) -> str:
    # same size as a real deposit (Relay and Aster calls carry 132 bytes)
    filler = "0x" + "5a" * 20
    return deposit_calldata(filler, 10**7, 10**4, filler, b"\x5a" * 132 if shape == "call" else b"",
                            2**32, "0x" + "5a" * 64 + "1b")


async def _l1_units(calldata: str) -> tuple[int, int]:
    """(L1 data gas in L2 units, current L2 base fee) for this calldata."""
    arg = encode(["address", "bool", "bytes"],
                 [to_checksum_address(settings.gasless_forwarder), False, bytes.fromhex(calldata[2:])])
    out = await rpc("eth_call", [{"to": NODE_INTERFACE, "data": "0x" + (_L1_SELECTOR + arg).hex()}, "latest"])
    l1, base_fee, _ = decode(["uint64", "uint256", "uint256"], bytes.fromhex(out[2:]))
    return l1, base_fee


async def refresh_gas() -> GasNow:
    global _gas
    blk = await rpc("eth_getBlockByNumber", ["latest", False])
    l1 = {shape: (await _l1_units(_sample_calldata(shape)))[0] for shape in _l2_units}
    _gas = GasNow(int(blk["number"], 16), int(blk["baseFeePerGas"], 16), l1, time.time())
    return _gas


async def run_gas_oracle() -> None:
    """Background task: keep the gas price current, block by block."""
    while True:
        try:
            await refresh_gas()
        except Exception as e:
            log.warning("gas oracle: %s", e)
        await asyncio.sleep(GAS_POLL_S)


async def gas_now() -> GasNow:
    if _gas is None or time.time() - _gas.ts > GAS_STALE_S:
        return await refresh_gas()
    return _gas


async def _eth_usd() -> float:
    from .rails import usd_price
    eth = await usd_price("ETH")
    if not eth:
        raise GaslessError("no ETH price for the network fee")
    return eth


def _to_fee(units: float, base_fee: int, eth: float) -> float:
    """Gas cost in USD, rounded to USDC's 6 decimals. No markup."""
    return round(units * base_fee / 1e18 * eth, 6)


def carried(user: str) -> float:
    """What this user still owes (+) or is owed (-) from earlier deposits."""
    from .db import db
    row = db.one("SELECT COALESCE(SUM(cost - charged), 0) AS b FROM gas_fees WHERE address = ?",
                 (user.lower(),))
    return float(row["b"]) if row else 0.0


def record(user: str, tx_hash: str, charged: float, cost_eth: float, eth_usd: float) -> None:
    from .db import db
    db.x("INSERT OR IGNORE INTO gas_fees(address, tx_hash, charged, cost_eth, eth_usd, cost, created_at) "
         "VALUES (?,?,?,?,?,?,?)", (user.lower(), tx_hash, charged, cost_eth, eth_usd,
                                    cost_eth * eth_usd, time.time()))


async def fee_usd(shape: str = "call") -> float:
    """Quote-time fee: latest block's base fee and L1 cost, measured L2 gas."""
    g = await gas_now()
    return _to_fee(_l2_units[shape] + g.l1_units[shape], g.base_fee, await _eth_usd())


async def fee_for(calldata: str, shape: str) -> float:
    """Sign-time fee for this exact deposit, at the latest block."""
    l1, base_fee = await _l1_units(calldata)
    return _to_fee(_l2_units[shape] + l1, base_fee, await _eth_usd())


def _measured(shape: str, rc: dict) -> None:
    l2 = int(rc["gasUsed"], 16) - int(rc.get("gasUsedForL1") or "0x0", 16)
    _l2_units[shape] = 0.7 * _l2_units[shape] + 0.3 * l2


# ---- relayer ---------------------------------------------------------------
class Relayer:
    """One hot key that only holds ETH for gas. Sends are serialised so the
    nonce sequence never forks."""

    def __init__(self, key: str):
        self.acct = Account.from_key(key)
        self.lock = asyncio.Lock()

    @property
    def address(self) -> str:
        return self.acct.address

    async def eth_balance(self) -> float:
        return int(await rpc("eth_getBalance", [self.address, "latest"]), 16) / 1e18

    async def send(self, to: str, data: str, on_hash=None, value: int = 0) -> dict:
        to = to_checksum_address(to)
        async with self.lock:
            call = {"from": self.address, "to": to, "data": data, "value": hex(value)}
            gas = int(int(await rpc("eth_estimateGas", [call]), 16) * 1.25)   # reverts surface here
            base = int((await rpc("eth_getBlockByNumber", ["latest", False]))["baseFeePerGas"], 16)
            nonce = int(await rpc("eth_getTransactionCount", [self.address, "pending"]), 16)
            tx = {"chainId": ARBITRUM_CHAIN_ID, "type": 2, "nonce": nonce, "to": to, "data": data,
                  "value": value, "gas": gas, "maxFeePerGas": base * 2, "maxPriorityFeePerGas": 0}
            signed = self.acct.sign_transaction(tx)
            h = "0x" + signed.hash.hex().removeprefix("0x")
            if on_hash:
                on_hash(h)                      # recorded before broadcast
            await rpc("eth_sendRawTransaction", ["0x" + signed.raw_transaction.hex().removeprefix("0x")])
        for _ in range(120):
            rc = await rpc("eth_getTransactionReceipt", [h])
            if rc:
                return rc
            await asyncio.sleep(0.5)
        raise GaslessError(f"deposit {h} not mined after 60s")


_relayer: Relayer | None = None


def relayer() -> Relayer:
    global _relayer
    if _relayer is None:
        _relayer = Relayer(settings.relayer_key)
    return _relayer


# ---- the one entry point the drivers use ------------------------------------
async def deposit(job, user: str, txs: list[dict], quoted_fee: float, label: str,
                  on_hash=None) -> tuple[str, float]:
    """Ask the wallet for one signature, submit through the forwarder, return
    (mined tx hash, fee charged). Raises GaslessError if nothing moved."""
    target, data, amount = intent_from_txs(txs)
    shape = _shape(data)
    r = relayer()
    if await r.eth_balance() < RELAYER_MIN_ETH:
        log.error("gasless relayer %s is low on ETH", r.address)
        raise GaslessError("deposits are paused for a moment (network fee wallet is being topped up)")
    valid_before = int(time.time()) + SIGN_WINDOW_S
    # this deposit's gas at the newest block + what earlier deposits left over.
    # Capped at the quoted fee (the amount reserved from cash); anything above
    # it simply stays carried to the next deposit.
    probe = deposit_calldata(to_checksum_address(user), amount, int(quoted_fee * 1e6), target, data,
                             valid_before, "0x" + "5a" * 64 + "1b")
    owed = carried(user)
    try:
        est = await fee_for(probe, shape)
    except Exception as e:                    # RPC hiccup: price from the quote instead
        if quoted_fee <= 0:
            raise GaslessError(f"could not price the network fee ({e})")
        log.warning("sign-time fee repricing failed (%s); using the quote", e)
        est = quoted_fee
    fee = max(0.0, est + owed)
    if quoted_fee > 0:
        fee = min(fee, quoted_fee)
    fee_units = int(round(fee * 1e6))
    fee = fee_units / 1e6
    note = "" if abs(owed) < 5e-7 else (f" (incl. ${owed:,.6f} from earlier deposits)" if owed > 0
                                        else f" (after ${-owed:,.6f} credit from earlier deposits)")
    td = authorization(user, amount, fee_units, target, data, valid_before)
    res = await job.ask({"kind": "sign", "label": label, "requests": [{
        "id": "auth", "kind": "typed_data", "typed_data": td,
        "label": f"{label} · network fee ${fee:,.6f}{note}"}]})
    sig = res["auth"]
    if recover(td, sig).lower() != user.lower():
        raise GaslessError("signature is not from your wallet")
    rc = await r.send(settings.gasless_forwarder,
                      deposit_calldata(to_checksum_address(user), amount, fee_units, target, data,
                                       valid_before, sig), on_hash=on_hash)
    if int(rc["status"], 16) != 1:
        raise GaslessError(f"deposit reverted: {rc['transactionHash']}")
    _measured(shape, rc)
    cost_eth = int(rc["gasUsed"], 16) * int(rc.get("effectiveGasPrice") or "0x0", 16) / 1e18
    try:
        eth_usd = await _eth_usd()
    except GaslessError:
        eth_usd = est / max(cost_eth, 1e-18) if cost_eth else 0.0   # no price: treat as exact
    record(user, rc["transactionHash"], fee, cost_eth, eth_usd)
    log.info("gasless deposit %s gas=%s cost=$%.6f charged=$%.6f", rc["transactionHash"],
             int(rc["gasUsed"], 16), cost_eth * eth_usd, fee)
    return rc["transactionHash"], fee
