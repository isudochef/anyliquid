"""Gasless deposits against a local fork of Arbitrum mainnet (anvil).

Deploys GaslessDeposit, funds a throwaway user with USDC, then pushes the
server's real deposit code (app.gasless) through every deposit shape we use:
a live Relay quote (Hyperliquid), Aster's depositFor, and a plain transfer
(Lighter's first deposit). Then tries to break it: a relayer changing the
destination, replaying a signature, calling USDC directly, an expired
authorization. Nothing touches mainnet.

    cd contracts && forge build
    cd ../server && .venv/bin/python scripts/gasless_fork_test.py
"""

import asyncio
import dataclasses
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import tempfile

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "fork_test.db")   # never the live DB

import httpx
from eth_abi import encode
from eth_account import Account
from eth_account.messages import encode_typed_data

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import gasless, rails  # noqa: E402
from app.config import ARB_USDC, settings  # noqa: E402
from app.venues import aster_live  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
ANVIL = os.path.expanduser("~/.foundry/bin/anvil")
PORT = 8546
RPC = f"http://127.0.0.1:{PORT}"
RELAYER_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"  # anvil #0
FEE_TO = "0x00000000000000000000000000000000000Fee00"
WHALE = "0x4cd00e387622c35bddb9b4c962c136462338bc31"     # Relay depository: holds USDC
ok = True


def check(name, cond, extra=""):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))


def rpc(method, params):
    r = httpx.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=60).json()
    if "error" in r:
        raise RuntimeError(r["error"])
    return r["result"]


def usdc_of(addr):
    return int(rpc("eth_call", [{"to": ARB_USDC, "data": "0x70a08231" + addr.lower()[2:].rjust(64, "0")},
                               "latest"]), 16)


def mine(tx):
    h = rpc("eth_sendTransaction", [{"gas": hex(1_000_000), **tx}])
    for _ in range(100):
        rc = rpc("eth_getTransactionReceipt", [h])
        if rc:
            return rc
        time.sleep(0.1)
    raise RuntimeError(f"not mined {h}")


class FakeJob:
    """Stands in for the browser: signs whatever typed data it is asked to."""
    def __init__(self, key):
        self.acct = Account.from_key(key)
        self.last = None

    async def ask(self, action):
        assert action["kind"] == "sign"
        out = {}
        for r in action["requests"]:
            self.last = r["typed_data"]
            out[r["id"]] = "0x" + self.acct.sign_message(
                encode_typed_data(full_message=r["typed_data"])).signature.hex().removeprefix("0x")
        return out


async def main():
    anvil = subprocess.Popen([ANVIL, "--fork-url", "https://arb1.arbitrum.io/rpc", "--port", str(PORT),
                              "--silent"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                rpc("eth_chainId", []); break
            except Exception:
                time.sleep(0.5)
        check("fork is Arbitrum", int(rpc("eth_chainId", []), 16) == 42161)

        # deploy
        art = json.loads((ROOT / "contracts/out/GaslessDeposit.sol/GaslessDeposit.json").read_text())
        relayer = Account.from_key(RELAYER_KEY).address
        rpc("anvil_setBalance", [relayer, hex(10**24)])
        code = art["bytecode"]["object"] + encode(["address", "address"], [ARB_USDC, FEE_TO]).hex()
        fwd = mine({"from": relayer, "data": code, "gas": hex(3_000_000)})["contractAddress"]
        print("forwarder", fwd)

        gasless.settings = dataclasses.replace(settings, mode="live", arbitrum_rpc=RPC,
                                               gasless_forwarder=fwd, relayer_key=RELAYER_KEY)
        gasless._http = None
        check("gasless enabled", gasless.enabled())

        # user with 50 USDC and no ETH
        user_key = Account.create().key.hex()
        user = Account.from_key(user_key).address
        rpc("anvil_impersonateAccount", [WHALE]); rpc("anvil_setBalance", [WHALE, hex(10**24)])
        mine({"from": WHALE, "to": ARB_USDC, "data": "0xa9059cbb" + user.lower()[2:].rjust(64, "0")
              + hex(50_000_000)[2:].rjust(64, "0")})
        check("user funded, no ETH", usdc_of(user) == 50_000_000 and int(rpc("eth_getBalance", [user, "latest"]), 16) == 0)
        job = FakeJob(user_key)

        async def run(name, txs, fee, amount, dest):
            u0, f0, d0 = usdc_of(user), usdc_of(FEE_TO), usdc_of(dest)
            h, charged = await gasless.deposit(job, user, txs, fee, name)
            check(f"{name}: charged no more than quoted", charged <= fee)
            fee = charged
            rc = rpc("eth_getTransactionReceipt", [h])
            fu = int(round(fee * 1e6))
            check(f"{name}: user paid amount+fee, no ETH", u0 - usdc_of(user) == amount + fu)
            check(f"{name}: destination got the amount", usdc_of(dest) - d0 == amount)
            check(f"{name}: fee to fee address", usdc_of(FEE_TO) - f0 == fu)
            check(f"{name}: forwarder holds nothing", usdc_of(fwd) == 0)
            print(f"     gas used {int(rc['gasUsed'], 16):,}")
            return h

        # 1. Hyperliquid via a live Relay quote
        body = await rails.relay_quote("hyperliquid", 5.0, user, user)
        txs = rails.relay_transactions(body)
        await run("Relay (Hyperliquid)", txs, 0.01, 5_000_000, txs[1]["to"])

        # 2. Aster depositFor
        await run("Aster depositFor", aster_live.deposit_transactions(user, 3.0), 0.01, 3_000_000, aster_live.BRIDGE)

        # 3. plain transfer (Lighter intent address)
        dest = "0x000000000000000000000000000000000000bEEF"
        await run("Lighter transfer", [rails.erc20_transfer(ARB_USDC, dest, 2.0)], 0.005, 2_000_000, dest)

        # ---- attacks ----------------------------------------------------
        target, data, amount = gasless.intent_from_txs([rails.erc20_transfer(ARB_USDC, dest, 1.0)])
        vb = int(time.time()) + 600
        td = gasless.authorization(user, amount, 0, target, data, vb)
        sig = (await job.ask({"kind": "sign", "requests": [{"id": "a", "typed_data": td}]}))["a"]
        evil = "0x000000000000000000000000000000000000dEaD"

        def attempt(calldata, to=fwd):
            try:
                rc = mine({"from": relayer, "to": to, "data": calldata, "gas": hex(600_000)})
                return int(rc["status"], 16) == 1
            except Exception:
                return False

        check("relayer can't change the destination",
              not attempt(gasless.deposit_calldata(user, amount, 0, evil, b"", vb, sig)))
        check("relayer can't raise the fee",
              not attempt(gasless.deposit_calldata(user, amount, 500_000, target, data, vb, sig)))
        s = bytes.fromhex(sig[2:])
        direct = "0xef55bec6" + encode(  # receiveWithAuthorization(...) called on USDC by the relayer
            ["address", "address", "uint256", "uint256", "uint256", "bytes32", "uint8", "bytes32", "bytes32"],
            [user, fwd, amount, 0, vb, bytes.fromhex(td["message"]["nonce"][2:]), s[64], s[:32], s[32:64]]).hex()
        check("authorization can't be used outside the forwarder", not attempt(direct, ARB_USDC))
        check("honest submit works", attempt(gasless.deposit_calldata(user, amount, 0, target, data, vb, sig)))
        check("signature can't be replayed",
              not attempt(gasless.deposit_calldata(user, amount, 0, target, data, vb, sig)))
        td2 = gasless.authorization(user, amount, 0, target, data, int(time.time()) - 10)
        sig2 = (await job.ask({"kind": "sign", "requests": [{"id": "a", "typed_data": td2}]}))["a"]
        check("expired authorization rejected",
              not attempt(gasless.deposit_calldata(user, amount, 0, target, data, int(time.time()) - 10, sig2)))
        try:
            gasless.intent_from_txs([rails.erc20_transfer(ARB_USDC, dest, 1.0)] * 3)
            check("odd deposit shapes refused", False)
        except gasless.GaslessError:
            check("odd deposit shapes refused", True)
        check("forwarder still empty", usdc_of(fwd) == 0)

        gp = int(rpc("eth_gasPrice", []), 16)
        print(f"fork gas price {gp / 1e9:.4f} gwei")
    finally:
        anvil.terminate()
    print("\nALL PASS" if ok else "\nSOME FAILED")
    sys.exit(0 if ok else 1)


asyncio.run(main())
