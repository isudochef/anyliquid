"""BNB Chain helpers for the Aster exit via BSC (cheaper and faster than Aster's
Arbitrum payout: $0.11 fee vs $0.51).

Route: Aster pays USDC to the user's own address on BSC -> the user's wallet
sends it to a Relay deposit address (one plain ERC-20 transfer) -> Relay pays
USDC on Arbitrum. Aster only pays out to the user's registered address, so the
wallet has to make that one BSC transfer; our relayer drips the few cents of
BNB it needs for gas. The chain plumbing itself is shared (evm_chain.py).
"""

from .evm_chain import BSC

BSC_CHAIN_ID = BSC.chain_id
BSC_USDC = "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d"     # Binance-Peg USDC, 18 decimals


async def usdc_units(address: str) -> int:
    return await BSC.token_units(BSC_USDC, address)


async def bnb_balance(address: str) -> float:
    return await BSC.native_balance(address)


async def ensure_gas(address: str) -> str | None:
    return await BSC.ensure_gas(address)


async def relay_exit_quote(user: str, units: int) -> dict:
    return await BSC.relay_exit_quote(BSC_USDC, user, units)
