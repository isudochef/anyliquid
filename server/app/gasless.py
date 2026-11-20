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

The fee is the measured gas cost (gas used x gas price x ETH price) with a
margin, so it follows Arbitrum gas instead of a flat guess.
"""

import asyncio
import logging
import time

import httpx
from eth_abi import encode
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
GAS_UNITS_DEFAULT = 300_000    # before the first measured deposit (fork: 133-156k L2 + Arbitrum L1 data)
MIN_FEE_USD = 0.001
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


# ---- fee -------------------------------------------------------------------
_gas_units = float(GAS_UNITS_DEFAULT)    # moving average of measured gasUsed
_price_cache: tuple[float, int] = (0.0, 0)


async def _gas_price() -> int:
    global _price_cache
    if time.time() - _price_cache[0] < 30:
        return _price_cache[1]
    p = int(await rpc("eth_gasPrice", []), 16)
    _price_cache = (time.time(), p)
    return p


async def fee_usd() -> float:
    """Expected gas cost of one deposit in USD, with margin."""
    from .rails import usd_price
    eth = await usd_price("ETH")
    if not eth:
        raise GaslessError("no ETH price for the network fee")
    cost = _gas_units * await _gas_price() / 1e18 * eth
    return round(max(MIN_FEE_USD, cost * settings.gas_fee_margin), 4)


def _measured(gas_used: int) -> None:
    global _gas_units
    _gas_units = 0.7 * _gas_units + 0.3 * gas_used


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

    async def send(self, to: str, data: str, on_hash=None) -> dict:
        to = to_checksum_address(to)
        async with self.lock:
            call = {"from": self.address, "to": to, "data": data}
            gas = int(int(await rpc("eth_estimateGas", [call]), 16) * 1.25)   # reverts surface here
            base = int((await rpc("eth_getBlockByNumber", ["latest", False]))["baseFeePerGas"], 16)
            nonce = int(await rpc("eth_getTransactionCount", [self.address, "pending"]), 16)
            tx = {"chainId": ARBITRUM_CHAIN_ID, "type": 2, "nonce": nonce, "to": to, "data": data,
                  "value": 0, "gas": gas, "maxFeePerGas": base * 2, "maxPriorityFeePerGas": 0}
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
async def deposit(job, user: str, txs: list[dict], fee: float, label: str, on_hash=None) -> str:
    """Ask the wallet for one signature, submit through the forwarder, return
    the mined tx hash. Raises GaslessError if nothing moved."""
    target, data, amount = intent_from_txs(txs)
    fee_units = int(round(fee * 1e6))
    r = relayer()
    if await r.eth_balance() < RELAYER_MIN_ETH:
        log.error("gasless relayer %s is low on ETH", r.address)
        raise GaslessError("deposits are paused for a moment (network fee wallet is being topped up)")
    valid_before = int(time.time()) + SIGN_WINDOW_S
    td = authorization(user, amount, fee_units, target, data, valid_before)
    res = await job.ask({"kind": "sign", "label": label, "requests": [{
        "id": "auth", "kind": "typed_data", "typed_data": td,
        "label": f"{label} · network fee ${fee:,.4f}"}]})
    sig = res["auth"]
    if recover(td, sig).lower() != user.lower():
        raise GaslessError("signature is not from your wallet")
    rc = await r.send(settings.gasless_forwarder,
                      deposit_calldata(to_checksum_address(user), amount, fee_units, target, data,
                                       valid_before, sig), on_hash=on_hash)
    if int(rc["status"], 16) != 1:
        raise GaslessError(f"deposit reverted: {rc['transactionHash']}")
    _measured(int(rc["gasUsed"], 16))
    log.info("gasless deposit %s gas=%s fee=$%s", rc["transactionHash"], int(rc["gasUsed"], 16), fee)
    return rc["transactionHash"]
