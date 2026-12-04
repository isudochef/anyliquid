"""Any EVM chain other than Arbitrum (our cash hub) that a venue needs the
user's wallet to act on: BNB Chain (Aster exit), Monad (Perpl), Robinhood
Chain (Arcus exit).

What every such chain needs is the same:
  - read a token balance and the native gas balance of the user's wallet
  - top the wallet up with a few cents of gas from our relayer before it has to
    send a transaction there (the user never holds MON / BNB themselves)
  - a Relay deposit-address quote back to Arbitrum USDC, so the way out is one
    plain ERC-20 transfer from the user's wallet
"""

import asyncio
from dataclasses import dataclass

import httpx
from eth_account import Account
from eth_utils import to_checksum_address

from .config import ARB_USDC, ARBITRUM_CHAIN_ID, settings


class ChainError(RuntimeError):
    pass


_DRIP_LOCKS: dict[int, asyncio.Lock] = {}


@dataclass(frozen=True)
class EvmChain:
    chain_id: int
    name: str
    rpc: str
    gas_symbol: str
    gas_floor: float          # below this the wallet can't pay for the next tx
    drip: float               # what the relayer sends when it tops up
    transfer_gas: int | None = 21000   # None: estimate (Orbit chains refuse a bare 21000)

    async def call(self, method: str, params: list, c: httpx.AsyncClient | None = None):
        own = c is None
        c = c or httpx.AsyncClient(timeout=15)
        try:
            r = (await c.post(self.rpc, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                              "params": params})).json()
        finally:
            if own:
                await c.aclose()
        if "error" in r:
            raise ChainError(f"{self.name} RPC {method}: {r['error']}")
        return r["result"]

    async def token_units(self, token: str, address: str) -> int:
        data = "0x70a08231" + address.lower().removeprefix("0x").rjust(64, "0")
        return int(await self.call("eth_call", [{"to": token, "data": data}, "latest"]), 16)

    async def native_balance(self, address: str) -> float:
        return int(await self.call("eth_getBalance", [address, "latest"]), 16) / 1e18

    async def block_number(self) -> int:
        return int(await self.call("eth_blockNumber", []), 16)

    async def eth_call(self, to: str, data: str) -> str:
        return await self.call("eth_call", [{"to": to, "data": data}, "latest"])

    async def wait_receipt(self, tx_hash: str, timeout_s: float = 60) -> dict:
        async with httpx.AsyncClient(timeout=15) as c:
            for _ in range(int(timeout_s)):
                rc = await self.call("eth_getTransactionReceipt", [tx_hash], c)
                if rc:
                    if rc["status"] != "0x1":
                        raise ChainError(f"{self.name} tx reverted: {tx_hash}")
                    return rc
                await asyncio.sleep(1)
        raise ChainError(f"{self.name} tx not mined after {timeout_s:.0f}s: {tx_hash}")

    async def ensure_gas(self, address: str, floor: float | None = None) -> str | None:
        """Top the wallet up to `drip` if it holds less than `floor` (default
        gas_floor). Returns the drip tx hash, or None if it already had enough."""
        floor = self.gas_floor if floor is None else floor
        if await self.native_balance(address) >= floor:
            return None
        # one relayer tx at a time per chain: concurrent drips would reuse a nonce
        lock = _DRIP_LOCKS.setdefault(self.chain_id, asyncio.Lock())
        async with lock:
            if await self.native_balance(address) >= floor:
                return None          # another drip to this wallet just landed
            return await self._drip(address, floor)

    async def _drip(self, address: str, floor: float) -> str:
        if not settings.relayer_key:
            raise ChainError(f"no relayer key to pay {self.gas_symbol} gas")
        acct = Account.from_key(settings.relayer_key)
        async with httpx.AsyncClient(timeout=15) as c:
            nonce = int(await self.call("eth_getTransactionCount", [acct.address, "pending"], c), 16)
            gp = int(await self.call("eth_gasPrice", [], c), 16)
            value = int(max(self.drip, floor) * 1e18)
            gas = self.transfer_gas
            if gas is None:
                est = await self.call("eth_estimateGas", [{"from": acct.address, "to": address,
                                                           "value": hex(value)}], c)
                gas, gp = int(int(est, 16) * 1.3), int(gp * 1.2)    # base fee can rise a block later
            raw = acct.sign_transaction({
                "to": to_checksum_address(address), "value": value,
                "gas": gas, "gasPrice": gp, "nonce": nonce,
                "chainId": self.chain_id}).raw_transaction.hex()
            h = await self.call("eth_sendRawTransaction", ["0x" + raw.removeprefix("0x")], c)
        await self.wait_receipt(h)
        return h

    async def relay_exit_quote(self, token: str, user: str, units: int) -> dict:
        """Relay deposit-address quote: `units` of `token` on this chain -> the
        user's Arbitrum USDC. The one step is an ERC-20 transfer to the deposit
        address; a failed fill refunds to the user's own address here."""
        body = {"user": user, "recipient": user, "refundTo": user,
                "originChainId": self.chain_id, "destinationChainId": ARBITRUM_CHAIN_ID,
                "originCurrency": token, "destinationCurrency": ARB_USDC,
                "tradeType": "EXACT_INPUT", "amount": str(units), "useDepositAddress": True}
        headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
        async with httpx.AsyncClient(timeout=20) as c:
            d = (await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)).json()
        if "steps" not in d:
            raise ChainError(f"relay quote {self.name} -> cash: {d.get('message', d)}")
        return d


def erc20_approve(token: str, spender: str, units: int, chain_id: int) -> dict:
    data = ("0x095ea7b3" + spender.lower().removeprefix("0x").rjust(64, "0")
            + hex(units)[2:].rjust(64, "0"))
    return {"chainId": chain_id, "to": token, "data": data, "value": "0"}


def call_uint(chain_id: int, to: str, selector: str, *args: int) -> dict:
    """A contract call whose arguments are all uint256 / bool."""
    data = selector + "".join(hex(int(a))[2:].rjust(64, "0") for a in args)
    return {"chainId": chain_id, "to": to, "data": data, "value": "0"}


BSC = EvmChain(56, "BNB Chain", settings.bsc_rpc, "BNB",
               gas_floor=0.000008,      # a transfer costs ~0.000002 BNB at 0.05 gwei
               drip=0.00002)            # ~1 cent; enough for several withdrawals
MONAD = EvmChain(143, "Monad", settings.monad_rpc, "MON",
                 gas_floor=0.05,        # approve + deposit ~0.03 MON at ~100 gwei (MON ~ $0.01)
                 drip=0.2)              # ~0.2 cents
ROBINHOOD = EvmChain(4663, "Robinhood Chain", settings.robinhood_rpc, "ETH",
                     gas_floor=0.000005,    # a USDG transfer ~0.000002 ETH at 0.02 gwei
                     drip=0.00002,          # ~6 cents; several withdrawals
                     transfer_gas=None)
# Veranta setup and exits: the user's wallet sends USDC approve / setDelegate /
# a Relay transfer on Base; each is ~50k gas at ~0.01 gwei
BASE = EvmChain(8453, "Base", settings.base_rpc, "ETH",
                gas_floor=0.000002,     # a few setup / exit txs
                drip=0.00001)           # ~2 cents
# Katana Perps exits: the user's wallet sends one vbUSDC transfer to Relay
KATANA = EvmChain(747474, "Katana", settings.katana_rpc, "ETH",
                  gas_floor=0.000002, drip=0.00001, transfer_gas=None)
# RISEx: read-only (withdraw nonce, fee quote); RISEx sponsors every RISE tx
RISE = EvmChain(4153, "RISE Chain", settings.rise_rpc, "ETH", gas_floor=0.0, drip=0.0)
