"""Deploy GaslessDeposit to Arbitrum One and print the server settings.

Reads RELAYER_KEY (pays the deploy gas) and FEE_ADDRESS (receives deposit
fees; fixed in the contract forever) from server/.env. Run once:

    cd contracts && forge build
    cd ../server && .venv/bin/python scripts/deploy_gasless.py           # dry run
    cd ../server && .venv/bin/python scripts/deploy_gasless.py --send    # deploy
"""

import asyncio
import json
import sys
from pathlib import Path

from eth_abi import encode
from eth_account import Account
from eth_utils import to_checksum_address

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import gasless  # noqa: E402
from app.config import ARB_USDC, ARBITRUM_CHAIN_ID, settings  # noqa: E402

ART = Path(__file__).resolve().parents[2] / "contracts/out/GaslessDeposit.sol/GaslessDeposit.json"


async def main(send: bool):
    if not settings.relayer_key or not settings.fee_address:
        sys.exit("set RELAYER_KEY and FEE_ADDRESS in server/.env first")
    acct = Account.from_key(settings.relayer_key)
    fee_to = to_checksum_address(settings.fee_address)
    code = json.loads(ART.read_text())["bytecode"]["object"] + encode(["address", "address"], [ARB_USDC, fee_to]).hex()
    eth = int(await gasless.rpc("eth_getBalance", [acct.address, "latest"]), 16) / 1e18
    gas = int(int(await gasless.rpc("eth_estimateGas", [{"from": acct.address, "data": code}]), 16) * 1.2)
    base = int((await gasless.rpc("eth_getBlockByNumber", ["latest", False]))["baseFeePerGas"], 16)
    print(f"relayer {acct.address}  {eth:.6f} ETH\nfee recipient {fee_to}\n"
          f"deploy gas ~{gas:,} at {base / 1e9:.3f} gwei = {gas * base * 2 / 1e18:.6f} ETH max")
    if not send:
        print("dry run; pass --send to deploy")
        return
    nonce = int(await gasless.rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
    tx = acct.sign_transaction({"chainId": ARBITRUM_CHAIN_ID, "type": 2, "nonce": nonce, "data": code,
                                "value": 0, "gas": gas, "maxFeePerGas": base * 2, "maxPriorityFeePerGas": 0})
    h = await gasless.rpc("eth_sendRawTransaction", ["0x" + tx.raw_transaction.hex().removeprefix("0x")])
    print("sent", h)
    for _ in range(120):
        rc = await gasless.rpc("eth_getTransactionReceipt", [h])
        if rc:
            break
        await asyncio.sleep(1)
    if not rc or int(rc["status"], 16) != 1:
        sys.exit(f"deploy failed: {rc}")
    print(f"\ndeployed. Add to server/.env:\nGASLESS_FORWARDER={to_checksum_address(rc['contractAddress'])}")


asyncio.run(main("--send" in sys.argv))
