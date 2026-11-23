"""BNB Chain helpers for the Aster exit via BSC (cheaper and faster than Aster's
Arbitrum payout: $0.11 fee vs $0.51).

Route: Aster pays USDC to the user's own address on BSC -> the user's wallet
sends it to a Relay deposit address (one plain ERC-20 transfer) -> Relay pays
USDC on Arbitrum. Aster only pays out to the user's registered address, so the
wallet has to make that one BSC transfer; our relayer drips the few cents of
BNB it needs for gas.
"""

import asyncio

import httpx
from eth_account import Account
from eth_utils import to_checksum_address

from .config import ARB_USDC, ARBITRUM_CHAIN_ID, settings

BSC_CHAIN_ID = 56
BSC_USDC = "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d"     # Binance-Peg USDC, 18 decimals
GAS_FLOOR_BNB = 0.000008      # a transfer costs ~0.000002 BNB at 0.05 gwei
DRIP_BNB = 0.00002            # ~1 cent; enough for several withdrawals


async def _rpc(c: httpx.AsyncClient, method: str, params: list):
    r = (await c.post(settings.bsc_rpc, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                              "params": params})).json()
    if "error" in r:
        raise RuntimeError(f"BSC RPC {method}: {r['error']}")
    return r["result"]


async def usdc_units(address: str) -> int:
    data = "0x70a08231" + address.lower().removeprefix("0x").rjust(64, "0")
    async with httpx.AsyncClient(timeout=10) as c:
        return int(await _rpc(c, "eth_call", [{"to": BSC_USDC, "data": data}, "latest"]), 16)


async def bnb_balance(address: str) -> float:
    async with httpx.AsyncClient(timeout=10) as c:
        return int(await _rpc(c, "eth_getBalance", [address, "latest"]), 16) / 1e18


async def ensure_gas(address: str) -> str | None:
    """Top the wallet up to DRIP_BNB if it can't pay for one transfer.
    Returns the drip tx hash, or None if it already had enough."""
    if await bnb_balance(address) >= GAS_FLOOR_BNB:
        return None
    if not settings.relayer_key:
        raise RuntimeError("no relayer key to pay BNB gas")
    acct = Account.from_key(settings.relayer_key)
    async with httpx.AsyncClient(timeout=15) as c:
        nonce = int(await _rpc(c, "eth_getTransactionCount", [acct.address, "pending"]), 16)
        gp = int(await _rpc(c, "eth_gasPrice", []), 16)
        raw = acct.sign_transaction({"to": to_checksum_address(address), "value": int(DRIP_BNB * 1e18),
                                     "gas": 21000, "gasPrice": gp, "nonce": nonce,
                                     "chainId": BSC_CHAIN_ID}).raw_transaction.hex()
        h = await _rpc(c, "eth_sendRawTransaction", ["0x" + raw.removeprefix("0x")])
        for _ in range(60):
            rc = await _rpc(c, "eth_getTransactionReceipt", [h])
            if rc:
                if rc["status"] != "0x1":
                    raise RuntimeError(f"BNB gas drip reverted: {h}")
                return h
            await asyncio.sleep(1)
    raise RuntimeError(f"BNB gas drip not mined: {h}")


async def relay_exit_quote(user: str, units: int) -> dict:
    """Relay deposit-address quote: BSC USDC (exact `units`) -> the user's
    Arbitrum USDC. The one step is an ERC-20 transfer to the deposit address;
    a failed fill refunds to the user's own BSC address."""
    body = {"user": user, "recipient": user, "refundTo": user,
            "originChainId": BSC_CHAIN_ID, "destinationChainId": ARBITRUM_CHAIN_ID,
            "originCurrency": BSC_USDC, "destinationCurrency": ARB_USDC,
            "tradeType": "EXACT_INPUT", "amount": str(units), "useDepositAddress": True}
    headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
    async with httpx.AsyncClient(timeout=20) as c:
        d = (await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)).json()
    if "steps" not in d:
        raise RuntimeError(f"relay quote BSC -> cash: {d.get('message', d)}")
    return d
