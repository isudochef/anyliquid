"""Live-path smoke test with throwaway keys. Moves no money.

Each check hits the REAL venue / Relay API. A venue that parses our payload and
rejects it for "no such account / no deposit" proves the format and signature
are right; a decode or signature error means they are wrong.

    .venv/bin/python scripts/live_smoke.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eth_account import Account
from eth_account.messages import encode_typed_data

from app import rails
from app.venues import hyperliquid_live, lighter_live
from app.venues.market_data import MarketHub

DOMAIN = hyperliquid_live._DOMAIN_TYPES


def sign_typed(acct, td):
    full = {**td, "types": {**td["types"], "EIP712Domain": DOMAIN}}
    return acct.sign_message(encode_typed_data(full_message=full)).signature.hex()


async def main():
    user, agent = Account.create(), Account.create()
    print("throwaway user", user.address, "agent", agent.address)

    # 1. HL onboarding: user-signed approveAgent built by us, signed like the browser would
    reqs = hyperliquid_live.onboarding_requests(agent.address)
    sig = "0x" + sign_typed(user, reqs[0]["typed_data"]).removeprefix("0x")
    hyperliquid_live.verify_signer(reqs[0]["typed_data"], sig, user.address)
    try:
        await hyperliquid_live.submit_user_action(reqs[0]["action"], sig)
        print("1. HL approveAgent: accepted (unexpected for an empty account)")
    except RuntimeError as e:
        print("1. HL approveAgent ->", str(e)[:160])

    # 2. HL agent order through the per-user ccxt client
    hub = MarketHub(["hyperliquid", "lighter"])
    await hub.start()
    t = hyperliquid_live.HyperliquidTrader(hub, user.address, agent.key.hex(), builder_approved=False)
    fill = await t.place("BTC", "buy", 0.0002, 3, False)
    print("2. HL agent order ->", fill.ok, (fill.error or "")[:200])
    await t.close()
    st = await hyperliquid_live.account_state(user.address, hub)
    print("   HL account_state(empty) ->", st.exists, st.equity, st.free)

    # 3. Lighter: account lookup + intent address + split-signing message build
    print("3. Lighter account for throwaway ->", await lighter_live.find_account_index(user.address))
    addr = await lighter_live.create_intent_address(user.address, 10)
    print("   intent address ->", addr)
    pending = lighter_live.build_api_key_registration(50000)
    print("   ChangePubKey messageToSign ->", pending["message"].replace("\n", " | ")[:160])
    await pending["_client"].close()
    st = await lighter_live.account_state(50000, hub)
    print("   lighter account_state(50000) ->", st.exists, round(st.equity, 2), len(st.positions), "positions")

    # 4. Relay: real transactions for the user's wallet
    body = await rails.relay_quote("hyperliquid", 20, user.address, user.address)
    txs = rails.relay_transactions(body)
    print("4. Relay HL deposit txs ->", [(x["to"][:10], x["label"]) for x in txs])
    q = await rails.quote("lighter", 50, account_exists=True)
    print("   lighter repeat-rail quote ->", q)
    print("   arbitrum USDC balance(throwaway) ->", await rails.arbitrum_usdc_balance(user.address))
    await hub.close()
    await aster_and_pacifica()


async def aster_and_pacifica():
    import base64
    import base58
    from solders.keypair import Keypair
    from app.venues import aster_live, pacifica_live

    # 5. Aster: user wallet registers an agent (allowed before any deposit),
    #    agent-signed read must then fail only with "deposit required"
    user, agent = Account.create(), Account.create()
    params, td = aster_live.agent_registration(user.address, agent.address)
    sig = "0x" + sign_typed(user, td).removeprefix("0x")
    aster_live.verify_signer(td, sig, user.address)
    print("5. Aster registerAndApproveAgent ->", await aster_live.register_agent(params, sig))
    hub = MarketHub(["aster", "pacifica"])
    await hub.start()
    t = aster_live.AsterTrader(hub, user.address, agent.address, agent.key.hex())
    try:
        await t.v3("v3/account")
    except Exception as e:
        print("   agent-signed v3/account ->", str(e)[:120])
    await t.close()
    print("   deposit txs ->", [(x["label"], x["data"][:10]) for x in
                              aster_live.deposit_transactions(user.address, 20)])

    # 6. Pacifica: bind agent with the user's Solana key; build + simulate deposit
    sol_user, sol_agent = Keypair(), Keypair()
    header, msg = pacifica_live.bind_message(str(sol_agent.pubkey()))
    import httpx
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{pacifica_live.API}/agent/bind", json={
            "account": str(sol_user.pubkey()),
            "signature": base58.b58encode(bytes(sol_user.sign_message(msg.encode()))).decode(),
            "timestamp": header["timestamp"], "expiry_window": header["expiry_window"],
            "agent_wallet": str(sol_agent.pubkey())})
    print("6. Pacifica agent/bind ->", r.text[:120])
    tx_b64, bh = await pacifica_live.build_deposit_tx(sol_user.pubkey(), 12)
    sim = await pacifica_live._rpc("simulateTransaction", [tx_b64, {
        "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True}])
    v = sim["value"]
    print("   simulate deposit (empty wallet) -> err:", v.get("err"))
    for line in (v.get("logs") or [])[:6]:
        print("     ", line[:140])
    await hub.close()


asyncio.run(main())
