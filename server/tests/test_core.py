"""Offline unit tests: no network. Run: .venv/bin/python -m pytest -q"""

import os
import tempfile

os.environ["DB_PATH"] = tempfile.mktemp(suffix=".db")
os.environ["APP_MODE"] = "paper"

import asyncio  # noqa: E402

import pytest  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_account.messages import encode_typed_data  # noqa: E402

from app import rails  # noqa: E402
from app.venues import hyperliquid_live  # noqa: E402
from app.venues.market_data import Asset, MarketHub, VenueMarket, walk_book  # noqa: E402
from app.venues.paper import PaperBroker  # noqa: E402


def test_walk_book_vwap_and_partial():
    asks = [[100, 1], [101, 1], [102, 1]]
    avg, filled = walk_book(asks, 2)
    assert filled == 2 and avg == pytest.approx(100.5)
    avg, filled = walk_book(asks, 5)
    assert filled == 3 and avg == pytest.approx(101)


class FakeEx:
    def __init__(self, markets):
        self.markets = markets


def _m(sym, base, settle="USDC", info=None, lev=10):
    return {"symbol": sym, "base": base, "settle": settle, "swap": True, "active": True,
            "id": sym, "info": info or {}, "limits": {"leverage": {"max": lev}}}


def test_catalog_merges_kprefix_hip3_and_filters_settle():
    hub = MarketHub(["hyperliquid", "lighter", "aster"])
    hub.ex = {
        "hyperliquid": FakeEx({
            "KPEPE/USDC:USDC": _m("KPEPE/USDC:USDC", "KPEPE"),
            "KAITO/USDC:USDC": _m("KAITO/USDC:USDC", "KAITO"),
            "XYZ-TSLA/USDC:USDC": _m("XYZ-TSLA/USDC:USDC", "XYZ-TSLA",
                                     info={"dex": "xyz", "name": "xyz:TSLA", "dayNtlVlm": "5"}),
            "FLX-TSLA/USDC:USDC": _m("FLX-TSLA/USDC:USDC", "FLX-TSLA",
                                     info={"dex": "flx", "name": "flx:TSLA", "dayNtlVlm": "1"})}),
        "lighter": FakeEx({"1000PEPE/USDC:USDC": _m("1000PEPE/USDC:USDC", "1000PEPE"),
                           "TSLA/USDC:USDC": _m("TSLA/USDC:USDC", "TSLA")}),
        "aster": FakeEx({"TSLA/USDT:USDT": _m("TSLA/USDT:USDT", "TSLA", "USDT"),
                         "TSLA/USD1:USD1": _m("TSLA/USD1:USD1", "TSLA", "USD1")}),
    }
    hub._build_catalog()
    assert set(hub.assets["1000PEPE"].markets) == {"hyperliquid", "lighter"}
    assert "KAITO" in hub.assets                       # real K-ticker untouched
    tsla = hub.assets["TSLA"]
    assert tsla.category == "tradfi"
    assert tsla.markets["hyperliquid"].native == "xyz:TSLA"   # most liquid HIP-3 dex wins
    assert tsla.markets["aster"].symbol == "TSLA/USDT:USDT"   # USD1 market filtered out


class StubHub:
    def __init__(self, book):
        self._book = book
        self.assets = {"BTC": Asset("BTC", markets={
            "lighter": VenueMarket("lighter", "BTC/USDC:USDC", "1", mark=100.0, max_leverage=50)})}

    def market(self, key, venue):
        a = self.assets.get(key)
        return a.markets.get(venue) if a else None

    async def book(self, venue, symbol, limit=50):
        return self._book


def test_paper_fill_margin_and_realized_pnl():
    hub = StubHub({"bids": [[99.9, 100]], "asks": [[100.1, 100]]})
    pb = PaperBroker(hub)
    uid = 4242
    pb.credit(uid, "lighter", 10)

    async def go():
        # 10x on $10 collateral: $100 notional fits, $200 does not
        too_big = await pb.place(uid, "lighter", "BTC", "buy", notional=200, leverage=10)
        assert not too_big.ok and "insufficient margin" in too_big.error
        f = await pb.place(uid, "lighter", "BTC", "buy", notional=90, leverage=10)
        assert f.ok and f.avg_px == pytest.approx(100.1) and f.fee == 0   # lighter: 0 fees
        hub._book = {"bids": [[110, 100]], "asks": [[110.2, 100]]}
        hub.assets["BTC"].markets["lighter"].mark = 110.1
        c = await pb.place(uid, "lighter", "BTC", "sell", qty=f.size, reduce_only=True)
        assert c.ok
        assert c.raw["realized_pnl"] == pytest.approx(f.size * (110 - 100.1))
        acct = await pb.account(uid, "lighter")
        assert not acct.positions
        assert acct.equity == pytest.approx(10 + f.size * 9.9)
    asyncio.run(go())


def test_hl_onboarding_typed_data_roundtrip():
    user, agent = Account.create(), Account.create()
    req = hyperliquid_live.onboarding_requests(agent.address)[0]
    td = req["typed_data"]
    assert td["primaryType"] == "HyperliquidTransaction:ApproveAgent"
    assert req["action"]["agentAddress"] == agent.address
    full = {**td, "types": {**td["types"], "EIP712Domain": hyperliquid_live._DOMAIN_TYPES}}
    sig = user.sign_message(encode_typed_data(full_message=full)).signature.hex()
    hyperliquid_live.verify_signer(td, sig, user.address)        # ok
    with pytest.raises(ValueError):
        hyperliquid_live.verify_signer(td, sig, agent.address)   # wrong signer


def test_erc20_transfer_calldata():
    tx = rails.erc20_transfer("0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
                              "0x00000000000000000000000000000000000000aa", 12.5)
    assert tx["data"].startswith("0xa9059cbb")
    assert tx["data"].endswith(hex(12_500_000)[2:].rjust(64, "0"))
    assert len(tx["data"]) == 2 + 8 + 64 + 64


# ---- rails / drivers -------------------------------------------------------
from app import cash  # noqa: E402
from app.venues import aster_live, pacifica_live  # noqa: E402


def test_aster_deposit_calldata():
    user = "0x00000000000000000000000000000000000000aa"
    approve, dep = aster_live.deposit_transactions(user, 25)
    assert approve["to"].lower() == "0xaf88d065e77c8cc2239327c5edb3a432268e5831"
    assert approve["data"][:10] == "0x095ea7b3" and aster_live.BRIDGE.lower()[2:] in approve["data"]
    assert dep["to"] == aster_live.BRIDGE
    body = dep["data"][10:]
    words = [body[i:i + 64] for i in range(0, len(body), 64)]
    assert dep["data"][:10] == "0xcf4a0c5e" and len(words) == 4
    assert words[1].endswith("aa")                 # forAddress = the user
    assert int(words[2], 16) == 25_000_000         # 6-decimal USDC
    assert int(words[3], 16) == 0                  # broker 0 = futures


def test_aster_agent_message_order():
    params, td = aster_live.agent_registration("0xUSER", "0xAGENT")
    msg = td["message"]["msg"]
    keys = [kv.split("=")[0] for kv in msg.split("&")]
    assert keys == ["user", "nonce", "agentName", "agentAddress", "expired", "signatureChainId",
                    "canSpotTrade", "canPerpTrade", "canWithdraw", "ipWhitelist"]
    assert "canWithdraw=false" in msg and td["domain"]["chainId"] == 56


def test_pacifica_deposit_instruction_layout():
    from solders.keypair import Keypair
    owner = Keypair().pubkey()
    ix = pacifica_live.deposit_instruction(owner, 12.5)
    assert ix.program_id == pacifica_live.PROGRAM_ID
    assert len(ix.data) == 16 and int.from_bytes(bytes(ix.data)[8:], "little") == 12_500_000
    metas = ix.accounts
    assert len(metas) == 10 and metas[0].pubkey == owner and metas[0].is_signer
    assert metas[1].pubkey == pacifica_live.ata(owner) and metas[1].is_writable
    assert metas[3].pubkey == pacifica_live.VAULT


def test_reservations_and_in_transit():
    uid = 9191
    r1 = cash.reserve(uid, 40, "job-a")
    r2 = cash.reserve(uid, 25, "job-b")
    assert cash.reserved(uid) == pytest.approx(65)
    m = cash.open_move(uid, "cash", "aster", 40, 0.05, "aster_bridge", "job-a", receive=39.95)
    assert cash.in_transit(uid) == 0                       # not sent yet
    cash.release(r1, "consumed")
    cash.update_move(m, sent=True)
    assert cash.reserved(uid) == pytest.approx(25)
    assert cash.in_transit(uid) == pytest.approx(39.95)
    cash.update_move(m, "done")
    cash.release(r2)
    assert cash.in_transit(uid) == 0 and cash.reserved(uid) == 0


def test_network_fee_same_for_every_venue(monkeypatch):
    import dataclasses
    monkeypatch.setattr(rails, "settings", dataclasses.replace(
        rails.settings, fee_address="0x00000000000000000000000000000000000000fe", network_fee_usd=0.02))

    async def go():
        for venue in ("aster", "lighter"):           # model-priced rails, no network calls
            q = (await rails.quote(venue, 20, account_exists=False)).to_dict()
            assert q["network_fee"] == 0.02
            assert q["deposit"] == pytest.approx(q["send"] - 0.02)
            assert q["receive"] <= q["deposit"]
            assert q["fee"] == pytest.approx(q["send"] - q["receive"])
            txs = rails.with_network_fee(q, [{"to": "0xdep", "data": "0x", "value": "0", "chainId": 42161}])
            assert len(txs) == 2 and txs[0]["to"] == "0xdep"     # deposit first, fee last
            assert txs[1]["to"].lower() == "0xaf88d065e77c8cc2239327c5edb3a432268e5831"
            assert txs[1]["data"].endswith(hex(20_000)[2:].rjust(64, "0"))
    asyncio.run(go())


def test_pacifica_network_fee_adds_solana_fee(monkeypatch):
    import dataclasses

    async def no_relay(*a):
        return None

    async def sol():
        return 200.0
    monkeypatch.setattr(rails, "_relay_cost", no_relay)
    monkeypatch.setattr(rails, "sol_usd", sol)
    monkeypatch.setattr(rails, "settings", dataclasses.replace(
        rails.settings, fee_address="0x00000000000000000000000000000000000000fe",
        network_fee_usd=0.02, solana_fee_payer_key="x"))

    async def go():
        pac = (await rails.quote("pacifica", 20, account_exists=True)).to_dict()
        ast = (await rails.quote("aster", 20, account_exists=True)).to_dict()
        assert ast["network_fee"] == pytest.approx(0.02)
        assert pac["network_fee"] == pytest.approx(0.02 + 10_000 / 1e9 * 200)   # + $0.002
        assert pac["deposit"] == pytest.approx(pac["send"] - pac["network_fee"])
    asyncio.run(go())


def test_sol_price_sources(monkeypatch):
    import time as _t

    class H:
        updated_at = _t.time()
        assets = {"SOL": Asset("SOL", markets={v: VenueMarket(v, "SOL", "SOL", mark=m) for v, m in
                                                (("a", 74.0), ("b", 75.0), ("c", 90.0))})}
    monkeypatch.setattr(rails, "hub", H())
    assert asyncio.run(rails.sol_usd()) == 75.0                 # median across venues

    class Boom:
        def __init__(self, *a, **k): raise RuntimeError("offline")
    H.updated_at = 0                                             # hub stale
    monkeypatch.setattr(rails.httpx, "AsyncClient", Boom)       # HL API down
    assert asyncio.run(rails.sol_usd()) == 75.0                 # last known
    monkeypatch.setattr(rails, "_last_px", {})
    assert asyncio.run(rails.sol_usd()) is None                 # nothing: no guess


def test_plan_pulls_covers_shortfall(monkeypatch):
    from app import router

    async def pq(venue, amount):
        on_top = 1.0 if venue == "lighter" else 0.0
        return {"venue": venue, "name": venue, "fee_in": 0.005, "fee_on_top": on_top,
                "fee": 0.005 + on_top, "eta_s": 7, "source": "t"}
    monkeypatch.setattr(rails, "pull_quote", pq)
    pulls, missing = asyncio.run(router.plan_pulls(7.36, {"hyperliquid": 25.54}))
    assert missing == 0 and len(pulls) == 1
    assert pulls[0]["receive"] >= 7.36 and pulls[0]["send"] <= 25.54
    pulls, missing = asyncio.run(router.plan_pulls(30, {"hyperliquid": 25.54}))
    assert pulls[0]["send"] == 25.54 and missing == pytest.approx(30 - (25.54 - 0.005), abs=0.01)
    # Lighter: $1 transfer fee on top, so at most balance - 1 can be sent; cheapest source first
    pulls, missing = asyncio.run(router.plan_pulls(30, {"lighter": 20.43, "hyperliquid": 15.0}))
    assert [p["venue"] for p in pulls] == ["hyperliquid", "lighter"]
    lp = pulls[1]
    assert lp["send"] <= 20.43 - 1.0 + 1e-9 and lp["fee"] == pytest.approx(lp["fee_in"] + 1.0)
    assert missing == 0


def test_live_book_summary():
    from app.venues.live_feed import summarize_book
    b = summarize_book([[100, 2], [99.5, 1], [98, 10]], [[100.2, 1], [100.9, 3], [102, 5]], levels=2)
    assert b["mid"] == pytest.approx(100.1) and b["spread_bps"] == pytest.approx(0.2 / 100.1 * 1e4)
    assert len(b["bids"]) == 2
    assert b["depth_bid_1pct"] == pytest.approx(100 * 2 + 99.5)        # 98 is >1% away
    assert b["depth_ask_1pct"] == pytest.approx(100.2 + 100.9 * 3)
    assert summarize_book([], [[1, 1]]) is None


def test_aster_withdraw_typed_data_roundtrip():
    user = Account.create()
    td = aster_live.withdraw_typed_data(user.address, "10.30", "0.51", 1795000000000000)
    assert td["domain"]["chainId"] == 42161 and td["message"]["destination"] == user.address
    assert td["message"]["destination Chain"] == "Arbitrum" and td["message"]["token"] == "USDC"
    full = {**td, "types": {**td["types"], "EIP712Domain": aster_live._DOMAIN_TYPES}}
    sig = user.sign_message(encode_typed_data(full_message=full)).signature.hex()
    aster_live.verify_signer(td, sig, user.address)


def test_gasless_intent_and_authorization(monkeypatch):
    """Deposit txs -> one USDC authorization whose nonce binds the deposit."""
    import dataclasses
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from app import gasless
    from app.config import ARB_USDC
    from app.venues import aster_live
    monkeypatch.setattr(gasless, "settings", dataclasses.replace(
        gasless.settings, gasless_forwarder="0x7701bA3aC760842318bc6C925c38aD762Ddc2E41"))
    acct = Account.create()
    target, data, amount = gasless.intent_from_txs(aster_live.deposit_transactions(acct.address, 3.0))
    assert target.lower() == aster_live.BRIDGE.lower() and amount == 3_000_000 and data[:4].hex() == "cf4a0c5e"
    t2, d2, a2 = gasless.intent_from_txs([rails.erc20_transfer(ARB_USDC, "0x" + "be" * 20, 2.5)])
    assert d2 == b"" and a2 == 2_500_000 and t2.lower() == "0x" + "be" * 20
    with pytest.raises(gasless.GaslessError):     # approve one contract, call another
        bad = aster_live.deposit_transactions(acct.address, 3.0)
        gasless.intent_from_txs([bad[0], {**bad[1], "to": "0x" + "11" * 20}])
    td = gasless.authorization(acct.address, amount, 10_000, target, data, 2_000_000_000)
    assert td["message"]["value"] == 3_010_000
    sig = acct.sign_message(encode_typed_data(full_message=td)).signature.hex()
    assert gasless.recover(td, sig) == acct.address
    # changing the destination changes the nonce, so the signature no longer fits
    other = gasless.authorization(acct.address, amount, 10_000, "0x" + "11" * 20, data, 2_000_000_000)
    assert other["message"]["nonce"] != td["message"]["nonce"]
    assert gasless.recover(other, sig) != acct.address
    cd = gasless.deposit_calldata(acct.address, amount, 10_000, target, data, 2_000_000_000, sig)
    assert cd.startswith("0x" + gasless.DEPOSIT_SELECTOR.hex())


def test_gas_true_up(monkeypatch, tmp_path):
    """Whatever one deposit over- or under-charged comes off / goes onto the next."""
    from app import db as dbmod, gasless
    monkeypatch.setattr(dbmod, "db", dbmod.DB(str(tmp_path / "t.db")))
    u = "0xAbC0000000000000000000000000000000000001"
    assert gasless.carried(u) == 0
    gasless.record(u, "0x01", charged=0.0132, cost_eth=3.3820902e-06, eth_usd=1759.15)  # overcharged
    assert gasless.carried(u) == pytest.approx(3.3820902e-06 * 1759.15 - 0.0132)       # ≈ -0.00725
    gasless.record(u, "0x01", charged=1.0, cost_eth=1.0, eth_usd=1.0)                  # same tx: ignored
    gasless.record(u, "0x02", charged=0.0, cost_eth=4.1e-06, eth_usd=1759.15)          # credit used up
    total_cost = (3.3820902e-06 + 4.1e-06) * 1759.15
    assert 0.0132 + 0.0 + gasless.carried(u) == pytest.approx(total_cost)              # pays exactly the gas
    assert gasless.carried(u.lower()) == gasless.carried(u)
    assert gasless._to_fee(168_000, 20_000_000, 1759.15) == round(168_000 * 2e7 / 1e18 * 1759.15, 6)


def test_history_replay():
    from app.history import build
    o = lambda i, side, size, px, ro=0, fee=0.0, venue="hyperliquid", asset="BTC": {
        "id": i, "venue": venue, "asset": asset, "side": side, "size": size, "avg_px": px,
        "fee": fee, "builder_fee": 0.0, "reduce_only": ro, "status": "filled", "created_at": float(i)}
    closed, realized, lots = build([
        {**o(1, "buy", 1, 100, fee=0.1), "leverage": 5}, o(2, "buy", 1, 110, fee=0.1),     # long 2 @ 105
        o(3, "sell", 2, 120, ro=1, fee=0.2),                            # close: +30 gross
        o(4, "sell", 1, 50, asset="ETH"), o(5, "buy", 1, 40, ro=1, asset="ETH"),   # short +10
        o(6, "sell", 1, 999, ro=1, asset="SOL"),                        # close of unknown open: ignored
        o(7, "buy", 1, 10, asset="XRP"), o(8, "sell", 3, 12, asset="XRP"),   # flip: +2, short 2 left open
    ])
    btc, eth, xrp = closed
    assert (btc["side"], btc["size"], btc["entry"], btc["exit"]) == ("long", 2, 105, 120)
    assert abs(btc["pnl"] - (30 - 0.4)) < 1e-9 and abs(realized[3] - 29.8) < 1e-9
    assert btc["leverage"] == 5 and eth["leverage"] is None
    assert eth["side"] == "short" and eth["pnl"] == 10
    assert xrp["pnl"] == 2 and 6 not in realized and len(closed) == 3
    assert [(l["asset"], l["side"], l["size"], l["entry"]) for l in lots] == [("XRP", "short", 2, 12)]


def test_perpl_scaling_and_liq():
    from app.venues import perpl_api as P
    from app.venues.perpl_live import liq_price
    m = {"config": {"price_decimals": 1, "size_decimals": 5, "initial_margin": 1500,
                    "maintenance_margin": 2500}, "funding_interval_sec": 1800}
    assert P.scale_px(m, 616403) == 61640.3 and P.scale_sz(m, 162) == 0.00162
    assert P.max_leverage(m) == 15 and abs(P.maintenance_fraction(m) - 0.04) < 1e-12
    assert abs(P.funding_h(m, 50) - 1e-4) < 1e-12          # 50 micros / 30 min
    # 10x long at 100 with 10% collateral: liquidated where equity = 4% of notional
    lp = liq_price(1, 100.0, 1.0, 10.0, 0.04)
    assert abs((10 + (lp - 100)) - 0.04 * lp) < 1e-9 and lp < 100
    sp = liq_price(2, 100.0, 1.0, 10.0, 0.04)
    assert abs((10 + (100 - sp)) - 0.04 * sp) < 1e-9 and sp > 100


def test_perpl_request_signature():
    import base64
    from app.venues import perpl_api as P
    k, _ = P.PerplKey.new()
    k.api_key = "tok"
    h = k.headers("GET", "/v1/trading/fills?count=1")
    canonical = "\n".join(["143", "GET", "/v1/trading/fills?count=1", h["X-API-Timestamp"],
                           h["X-API-Nonce"],
                           "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"])
    sig = base64.urlsafe_b64decode(h["X-API-Signature"] + "==")
    k.sk.public_key().verify(sig, canonical.encode())      # raises if wrong
    assert "=" not in h["X-API-Signature"] and h["X-API-Key"] == "tok"


def test_arcus_order_payload_ticks_and_units():
    from decimal import Decimal

    from app.venues import arcus_api as A
    m = {"marketId": 1, "tickSize": "0.1", "stepSize": "0.00000001", "baseAsset": "BTC",
         "tickTiers": [{"upToPrice": "500000", "tick": "0.1"}, {"upToPrice": "1000000", "tick": "0.2"},
                       {"tick": "5"}]}
    assert A.snap_price(m, 60123.47, "buy") == Decimal("60123.4")
    assert A.snap_price(m, 60123.41, "sell") == Decimal("60123.5")
    assert A.snap_price(m, 600000.3, "buy") == Decimal("600000.2")       # coarser band
    assert A.floor_qty(m, 0.123456789) == Decimal("0.12345678")
    p = A.order_payload("0xAbC0000000000000000000000000000000000001", m, "sell", Decimal("60123.5"),
                        Decimal("0.001"), True, 1_800_000_000_000_000, 1_700_000_000_000_000_000, "cid1")
    assert p == ('{"ad":"0xabc0000000000000000000000000000000000001","ai":0,"c":"cid1",'
                 '"ct":1700000000000000000,"g":1800000000000000000,"m":1,"op":1,"p":601235,'
                 '"q":100000,"r":1,"s":1,"t":2,"v":1}')
    assert A.quote_units(12.3456789) == 12_345_678_000                    # 6 dp on-chain, 9 dp engine
    assert A.max_leverage({"initialMarginFraction": "0.05", "offHoursInitialMarginFraction": "0.075"}) == 13.33


def test_arcus_deposit_calls_and_typed_data():
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    from app.venues import arcus_api as A
    owner = "0x00000000000000000000000000000000000000aa"
    approve, dep = A.deposit_calls(owner, 10_000_000)
    assert approve["to"] == A.USDG and approve["data"].startswith("0x095ea7b3")
    assert A.DEPOSIT_PROXY[2:] in approve["data"]
    words = [dep["data"][10 + 64 * i:10 + 64 * (i + 1)] for i in range(5)]
    assert dep["data"][:10] == A.DEPOSIT_SEL and words[0].endswith("aa") and int(words[1], 16) == 0
    assert words[2].endswith(A.USDG[2:]) and int(words[3], 16) == 10_000_000 and int(words[4], 16) == 1
    w = Account.create()
    key, _ = A.ArcusKey.new()
    for td in (A.api_key_typed_data(key, "Anyliquid", 1_800_000_000_000, "1"),
               A.withdraw_typed_data(w.address, 5_000_000_000, "2")):
        sig = w.sign_message(encode_typed_data(full_message=A.full_typed(td))).signature.hex()
        assert Account.recover_message(encode_typed_data(full_message=A.full_typed(td)),
                                       signature=sig) == w.address
        assert set(A.rsv(sig)) == {"r", "s", "v"} and A.rsv(sig)["v"] in ("0x1b", "0x1c")


def test_arcus_cross_liq():
    from app.venues.arcus_live import cross_liq
    # $100 equity, long 1 @ 1000, mmf 2%, nothing else: liq where 100 + (L-1000) = 0.02 L
    L = cross_liq(1.0, 1000.0, 0.02, 100.0, 0.0)
    assert abs(L - 900 / 0.98) < 1e-6
    S = cross_liq(-1.0, 1000.0, 0.02, 100.0, 0.0)                      # short: above the mark
    assert S > 1000 and abs(100 - (S - 1000) - 0.02 * S) < 1e-6
    assert cross_liq(1.0, 1000.0, 0.02, 5000.0, 0.0) is None            # can't be liquidated


def test_risex_typehashes_and_order_packing():
    from eth_utils import keccak
    from app.venues import risex_api as R
    th = lambda s: "0x" + keccak(text=s).hex()
    # typehashes read off RISEx's mainnet Authorization contract (developer docs)
    assert th("VerifyWitness(address account,address target,bytes32 hash,uint48 nonceAnchor,"
              "uint8 nonceBitmap,uint32 deadline)") == \
        "0x055e6bcbf2ba5ff1c2ba5dc95b6648a5de6aaab3185251a34e3b88c11e116821"
    # docs' worked example: BTC (1), 200 steps, 550248 ticks, postOnly + Limit + GTC, Buy
    flags = (1 << 1) | (1 << 5)
    want = (1 << 70) | (200 << 38) | (550248 << 14) | (flags << 6) | (1 << 1)
    assert R.pack_order(1, 200, 550248, False, False, order_type=1, tif=0, post_only=True) == want
    ioc_sell_ro = R.pack_order(1, 200, 550248, True, True)
    assert (ioc_sell_ro >> 6) & 0xFF == 1 | 1 << 2 | 1 << 5 | 3 << 6
    w = lambda v: int(v).to_bytes(32, "big")
    assert R.place_hash(want) == keccak(keccak(b"RISE_PERPS_PLACE_ORDER_V1") + w(1) + w(want) + w(0) + w(0) + w(0))
    m = {"config": {"step_size": "0.000001", "step_price": "0.1"}}
    assert R.floor_steps(m, 0.0002009) == 200
    assert R.price_ticks(m, 55024.87, "buy") == 550248 and R.price_ticks(m, 55024.81, "sell") == 550249


def test_risex_withdraw_permit_recovers():
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from app.venues import risex_api as R
    a = Account.create()
    dom = {"name": "RISEx.CollateralManager", "version": "1", "chainId": 4153,
           "verifyingContract": "0x2c03c7d7e2974c6599b6b108879109281ef3f818"}
    td = R.withdraw_td(dom, a.address, 25_000_000, 1_000_000, 0, 1_800_000_000, a.address)
    assert td["message"]["witness"]["netAmount"] == 24_000_000
    sig = a.sign_message(encode_typed_data(full_message=R.full(td))).signature.hex()
    assert R.recover(td, "0x" + sig.removeprefix("0x")).lower() == a.address.lower()


def test_login_binds_privy_id_and_verified_email(monkeypatch):
    from eth_account.messages import encode_defunct
    from fastapi import HTTPException
    from app import auth

    def sign_in(acct, did, privy_info, client_email="typed@example.com"):
        monkeypatch.setattr(auth, "verify_privy", lambda t: {"sub": did} if did else {})
        monkeypatch.setattr(auth, "privy_user", lambda d: privy_info)
        n = auth.new_nonce(acct.address)
        sig = acct.sign_message(encode_defunct(text=auth.login_message(acct.address, n))).signature.hex()
        return auth.login(acct.address, "0x" + sig.removeprefix("0x"), client_email, "tok")["user"]

    a, b = Account.create(), Account.create()
    # no app secret: the DID is still stored, the client email kept
    u = sign_in(a, "did:privy:aaa", None)
    assert u["privy_id"] == "did:privy:aaa" and u["email"] == "typed@example.com"
    # with the secret: Privy's email replaces the typed one
    u = sign_in(a, "did:privy:aaa", {"email": "real@example.com", "wallets": {a.address.lower()}})
    assert u["email"] == "real@example.com"
    # the same Privy login can't sign in with another wallet, nor this wallet with another login
    with pytest.raises(HTTPException):
        sign_in(b, "did:privy:aaa", None)
    with pytest.raises(HTTPException):
        sign_in(a, "did:privy:zzz", None)
    # Privy says the wallet isn't theirs
    with pytest.raises(HTTPException):
        sign_in(b, "did:privy:bbb", {"email": "b@example.com", "wallets": {"0xdead"}})


def test_candle_window_and_weekly():
    import time
    from app.venues.sources import weekly, window
    now = int(time.time() * 1000)
    step, start, end = window("1h", now - 2000 * 3600_000, 2000, 1500)   # venue caps at 1500
    assert step == 3600 and end <= now and end - start == 1500 * 3600_000   # newest 1500 kept
    mon = 1795392000_000                                                     # Mon 2026-11-23 00:00 UTC
    days = [[mon + i * 86400_000, 10 + i, 20 + i, 5, 11 + i, 1.0] for i in range(9)]
    w = weekly(days)
    assert [r[0] for r in w] == [mon, mon + 7 * 86400_000]
    assert w[0][1:] == [10, 26, 5, 17, 7.0] and w[1][1] == 17


def test_profile_username_and_avatar():
    import base64 as b64
    from fastapi.testclient import TestClient
    from app import auth
    from app.db import db
    from app.main import app
    ids = [db.x("INSERT INTO users(address, created_at) VALUES (?, 0)", (Account.create().address.lower(),))
           for _ in range(2)]
    c = TestClient(app)
    as_ = lambda uid: {"user": db.one("SELECT * FROM users WHERE id=?", (uid,))}
    app.dependency_overrides[auth.current_user] = lambda: as_(ids[0])["user"]
    pic = "data:image/jpeg;base64," + b64.b64encode(b"\xff\xd8 tiny jpeg").decode()
    r = c.post("/api/me/profile", json={"username": "Moon_Boy", "avatar": pic})
    assert r.status_code == 200 and r.json()["user"]["username"] == "Moon_Boy" and r.json()["user"]["avatar"] == pic
    assert c.post("/api/me/profile", json={"username": "no"}).status_code == 400            # too short
    assert c.post("/api/me/profile", json={"avatar": "javascript:alert(1)"}).status_code == 400
    r = c.post("/api/me/profile", json={"avatar": ""})                                       # remove picture,
    assert r.json()["user"]["avatar"] is None and r.json()["user"]["username"] == "Moon_Boy"  # name untouched
    app.dependency_overrides[auth.current_user] = lambda: as_(ids[1])["user"]
    assert c.post("/api/me/profile", json={"username": "moon_boy"}).status_code == 409      # case-insensitive
    app.dependency_overrides.clear()


def test_privy_webhook_verifies_and_fills_user(monkeypatch):
    import base64 as b64, hashlib, hmac, json, time as t
    from dataclasses import replace
    from fastapi.testclient import TestClient
    from app import privy_webhook
    from app.db import db
    from app.main import app
    secret = "whsec_" + b64.b64encode(b"k" * 24).decode()
    monkeypatch.setattr(privy_webhook, "settings", replace(privy_webhook.settings, privy_webhook_secret=secret))
    addr = Account.create().address.lower()
    uid = db.x("INSERT INTO users(address, created_at) VALUES (?, 0)", (addr,))
    body = json.dumps({"type": "user.wallet_created", "user": {"id": "did:privy:hook1", "linked_accounts": [
        {"type": "email", "address": "Real@Example.com"},
        {"type": "wallet", "address": addr.upper().replace("0X", "0x"), "chain_type": "ethereum"},
        {"type": "wallet", "address": "So1anaAddr", "chain_type": "solana"}]}}).encode()
    ts = str(int(t.time()))
    sig = b64.b64encode(hmac.new(b"k" * 24, f"msg_1.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    h = {"svix-id": "msg_1", "svix-timestamp": ts, "svix-signature": f"v1,{sig}"}
    c = TestClient(app)
    assert c.post("/api/webhooks/privy", content=body, headers={**h, "svix-signature": "v1,AAAA"}).status_code == 400
    assert c.post("/api/webhooks/privy", content=body, headers=h).json() == {"ok": True}
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    assert u["privy_id"] == "did:privy:hook1" and u["email"] == "real@example.com"
    assert c.post("/api/webhooks/privy", content=body, headers=h).json()["duplicate"] is True
    old = str(int(t.time()) - 600)
    sig_old = b64.b64encode(hmac.new(b"k" * 24, f"msg_2.{old}.".encode() + body, hashlib.sha256).digest()).decode()
    assert c.post("/api/webhooks/privy", content=body,
                  headers={"svix-id": "msg_2", "svix-timestamp": old, "svix-signature": f"v1,{sig_old}"}).status_code == 400


def test_veranta_onboarding_txs_and_intent_gate():
    from eth_account.messages import encode_typed_data
    from eth_utils import keccak
    from app.venues import veranta_api as V
    from app.venues.veranta_live import parse_trades
    d = "0x" + "ab" * 20
    tx = V.set_delegate_tx(d, 1804067012)
    # matches Veranta's own /v2/delegate/set for the same inputs (checked 2026-12-03)
    assert tx["to"] == V.TRADING_ROUTER and tx["data"] == (
        "0xd6a510d9" + ("ab" * 20).rjust(64, "0") + "6b87e0c4".rjust(64, "0"))
    ap = V.approve_tx()
    assert ap["to"] == V.USDC and ap["data"][:10] == "0x095ea7b3" and V.TRADING_STORAGE.lower()[2:] in ap["data"]
    # digest gate: our hash of an intent must equal the one Veranta reports
    intent = {"domain": {"name": "AvantisTrading", "version": "1", "chainId": 8453,
                         "verifyingContract": V.TRADING_ROUTER},
              "primaryType": "CloseTradeReq",
              "types": {"CloseTradeReq": [{"name": "_trader", "type": "address"},
                                          {"name": "_amount", "type": "uint256"}]},
              "message": {"_trader": "0x" + "11" * 20, "_amount": "10000000"}}
    full = {**V.typed(intent), "types": {"EIP712Domain": V._EIP712_DOMAIN, **V.typed(intent)["types"]}}
    m = encode_typed_data(full_message=full)
    intent["digest"] = "0x" + keccak(b"\x19" + m.version + m.header + m.body).hex()
    assert V.digest_ok(intent)
    key = V.Delegate.new()[0]
    assert V.recover(intent, key.sign(intent)) == key.address
    with pytest.raises(V.VerantaError):
        V.Delegate.new()[0].sign({**intent, "digest": "0x" + "00" * 32})
    t = parse_trades([{"trade": {"pairIndex": "0", "index": "1", "initialPosToken": "9955000",
                                 "positionSizeUSDC": "10000000", "openPrice": "15400000000000",
                                 "buy": False, "leverage": "100000000000", "timestamp": "1796000000"},
                       "liquidationPrice": "16800000000000", "coinExposure": "0"}])[0]
    assert t["collateral"] == 9.955 and t["leverage"] == 10 and t["open"] == 1540 and not t["long"]
    assert abs(t["size"] - 9.955 * 10 / 1540) < 1e-12 and t["liq"] == 1680


def test_plan_pulls_covers_a_small_shortfall(monkeypatch):
    from app import router
    async def pq(v, amount):
        fee = {"hyperliquid": 0.003, "lighter": 0.02}[v]
        return {"venue": v, "name": v, "fee_in": fee, "fee_on_top": 1.0 if v == "lighter" else 0.0,
                "fee": fee + (1.0 if v == "lighter" else 0.0), "eta_s": 10, "source": "model"}
    monkeypatch.setattr(router.rails, "pull_quote", pq)
    # $0.20 short with $2.67 on Hyperliquid: pull $1 from it instead of refusing
    pulls, missing = asyncio.run(router.plan_pulls(0.20, {"hyperliquid": 2.66}))
    assert missing == 0 and pulls[0]["venue"] == "hyperliquid" and pulls[0]["send"] == 1.0
    # only Lighter (its $1 fee on a $1 pull) is not worth it
    pulls, missing = asyncio.run(router.plan_pulls(0.20, {"lighter": 1.5}))
    assert not pulls and missing == 0.20


def test_katana_formats_and_signing():
    import uuid as _uuid
    from app.venues import katana_api as K
    assert K.pips(0.1) == "0.10000000" and K.pips("250.05") == "250.05000000" and K.pips(1.234567891) == "1.23456789"
    assert str(K.floor_to(0.01239, "0.00010000")) == "0.01230000"
    n = str(_uuid.uuid1())
    assert K.nonce_int(n) == int(n.replace("-", ""), 16)
    a, d = Account.create(), Account.create()
    td = K.order_td(a.address, n, "ETH-USD", "sell", "0.01230000", True, d.address)
    assert td["domain"] == {"name": "KatanaPerps", "version": "2.0.0", "chainId": 747474,
                            "verifyingContract": K.EXCHANGE}
    assert td["message"]["orderSide"] == 1 and td["message"]["isReduceOnly"] is True
    key = K.SessionKey(d.key.hex())
    assert K.recover(td, key.sign(td)) == d.address
    # browser-signed messages carry the uint128 nonce as a string
    assoc = K.association_td(a.address, n)
    assert isinstance(assoc["message"]["nonce"], str)
    assert K.recover(assoc, K.SessionKey(a.key.hex()).sign(assoc)) == a.address
    calls = K.deposit_calls("0x" + "11" * 20, 10_000_000)
    assert calls[0]["to"] == K.VBUSDC and calls[1]["to"] == K.EXCHANGE
    assert calls[1]["data"].startswith(K.DEPOSIT_SEL) and calls[1]["data"].endswith("11" * 20)


def test_exit_estimate_uses_own_history():
    from app.db import db
    rails._eta_hist.clear()
    # no history yet: the venue's estimate
    e = asyncio.run(rails.exit_estimate("aster", 10))
    assert e["source"] == "estimate" and e["eta_s"] == 300 and e["fee"] == 0.51
    for d in (10, 20, 13):
        db.x("INSERT INTO moves(user_id,src,dst,amount,fee,rail,status,created_at,done_at) "
             "VALUES (1,'aster','cash',10,0.51,'aster_exit','done',?,?)", (1000.0, 1000.0 + d))
    db.x("INSERT INTO moves(user_id,src,dst,amount,fee,rail,status,created_at,done_at) "
         "VALUES (1,'aster','cash',10,0.51,'aster_exit','cancelled',1000,1999)")
    rails._eta_hist.clear()
    e = asyncio.run(rails.exit_estimate("aster", 10))
    assert e["source"] == "history" and e["eta_s"] == 13 and e["samples"] == 3
    p = asyncio.run(rails.exit_estimate("pacifica", 10, parked=True))
    assert p["fee"] == 0.05


def test_parallel_exits_never_share_one_arrival(monkeypatch):
    """Move all to cash: a Relay exit landing must not confirm a sibling
    (e.g. RISEx/LayerZero) that is still on its way."""
    from app import cash as cash_mod
    from app.venues import driver as D
    bal = {"v": 110.0}                         # baseline 100; only the $10 Relay exit has landed
    async def fake_bal(_a): return bal["v"]
    async def fake_status(rid): return "success" if rid == "r-A" else "pending"
    monkeypatch.setattr(D.rails, "arbitrum_usdc_balance", fake_bal)
    monkeypatch.setattr(cash_mod, "relay_status", fake_status)
    monkeypatch.setattr(cash_mod, "update_move", lambda *a, **k: None)
    monkeypatch.setattr(D, "CREDIT_POLL_S", 0.01)
    g = D.new_exit_group()
    a = D.FundCtx(1, None, 10.0, 0.0, 100.0, group=g)
    a.note(relay_request_id="r-A")
    b = D.FundCtx(2, None, 5.0, 0.0, 100.0, group=g)      # no Relay id: goes by balance
    drv = D.VenueDriver(None)
    asyncio.run(drv.wait_cash({"address": "0x0"}, a, timeout_s=1))   # confirmed by its own status
    with pytest.raises(D.DepositFailed):                             # $110 is A's money, not B's
        asyncio.run(drv.wait_cash({"address": "0x0"}, b, timeout_s=0.1))
    bal["v"] = 115.0
    asyncio.run(drv.wait_cash({"address": "0x0"}, b, timeout_s=1))


def test_job_wallet_prompts_take_turns():
    from app.jobs import Job
    j = Job({"id": 1}, "withdraw", {})
    j.save = lambda: None
    seen = []
    async def run():
        t1 = asyncio.create_task(j.ask({"kind": "sign", "n": 1}))
        t2 = asyncio.create_task(j.ask({"kind": "sign", "n": 2}))
        await asyncio.sleep(0.01)
        seen.append(j.action["n"]); j.resolve({"results": {"ok": 1}})
        await asyncio.sleep(0.01)
        seen.append(j.action["n"]); j.resolve({"results": {"ok": 2}})
        return await t1, await t2
    r1, r2 = asyncio.run(run())
    assert seen == [1, 2] and r1 == {"ok": 1} and r2 == {"ok": 2}


def test_minimums_learned_from_rejections():
    from app import minimums
    pac = ('pacifica {"success":false,"error":"Order amount too low for 7gheRH54yuCz9tdTnPB5EF1Uzv6T8LAMoGQqx5mJ9hLU: '
           '9.4280 < 10","error_id":"invalid_amount"}')
    assert minimums.is_too_small(pac)
    assert minimums.is_too_small("Perpl refused the order: order under the minimum")
    assert not minimums.is_too_small("Perpl refused the order: last exec block too high")
    assert minimums.learn("pacifica", "AAVE", pac, 10.0) == 10.0          # stated limit
    assert minimums.learn("perpl", "ETH", "order under the minimum", 8.0) == pytest.approx(8.4)
    assert minimums.learn("perpl", "ETH", "order under the minimum", 5.0) == pytest.approx(8.4)  # never lowers
    assert minimums.get("perpl", "ETH") == pytest.approx(8.4) and minimums.get("perpl", "BTC") == 0


def _runner_with_attempts(monkeypatch, outcomes):
    from app import jobs
    runner = jobs.JobRunner(acc=None)
    calls = []

    async def fake_once(j, picked, tag):
        calls.append((picked, tag))
        return outcomes[len(calls) - 1](j, picked)

    monkeypatch.setattr(runner, "_trade_once", fake_once)
    return runner, calls


def test_trade_retries_once_when_order_too_small(monkeypatch):
    from app import jobs, minimums
    small = lambda j, picked: {"venue": "pacifica", "error": "Order amount too low: 9.4280 < 10",
                               "step": j.step("order", "Long SOL 10x on Pacifica"), "notional": 10.0}
    ok = lambda j, picked: {"venue": "lighter", "size": 0.1}
    runner, calls = _runner_with_attempts(monkeypatch, [small, ok])
    j = jobs.Job({"id": 1}, "trade", {"asset": "SOL", "side": "buy", "margin": 1, "leverage": 10})
    out = asyncio.run(runner._trade(j))
    assert out["venue"] == "lighter" and calls == [(None, ""), (None, "_2")]
    assert j.steps[0]["status"] == "failed" and "trying the next cheapest" in j.steps[0]["detail"]
    assert minimums.get("pacifica", "SOL") == 10.0

    # a venue the user picked is never swapped for another
    runner, calls = _runner_with_attempts(monkeypatch, [small, ok])
    j = jobs.Job({"id": 1}, "trade", {"asset": "SOL", "side": "buy", "margin": 1, "leverage": 10, "venue": "pacifica"})
    with pytest.raises(jobs.JobFailed):
        asyncio.run(runner._trade(j))
    assert len(calls) == 1

    # other rejections fail straight away
    other = lambda j, picked: {"venue": "aster", "error": "price moved", "step": j.step("order", "x"), "notional": 10.0}
    runner, calls = _runner_with_attempts(monkeypatch, [other, ok])
    with pytest.raises(jobs.JobFailed):
        asyncio.run(runner._trade(jobs.Job({"id": 1}, "trade", {"asset": "SOL", "side": "buy", "margin": 1, "leverage": 10})))
    assert len(calls) == 1


def test_pause_refuses_new_jobs():
    from app import jobs, maintenance
    runner = jobs.JobRunner(acc=None)
    maintenance.pause()
    try:
        assert maintenance.paused() and maintenance.remaining_s() > 800
        with pytest.raises(jobs.Paused):
            runner.submit({"id": 1}, "trade", {"asset": "BTC"})
    finally:
        maintenance.resume()
    assert not maintenance.paused()


def test_tpsl_validate():
    from app import tpsl
    assert tpsl.validate("long", 100, 110, 90) is None
    assert tpsl.validate("short", 100, 90, 110) is None
    assert "above" in tpsl.validate("long", 100, 95, None)
    assert "below" in tpsl.validate("long", 100, None, 105)
    assert "below" in tpsl.validate("short", 100, 105, None)
    assert "liquidation" in tpsl.validate("long", 100, None, 80, liq=85)
    assert "liquidation" in tpsl.validate("short", 100, None, 120, liq=115)
    assert tpsl.validate("long", 100, None, 90, liq=85) is None


class _VM:
    def __init__(self, symbol, mark=100.0, hip3=False):
        self.symbol, self.mark, self.hip3, self.native = symbol, mark, hip3, symbol


class _Hub:
    def __init__(self, vm):
        self.vm = vm

    def market(self, asset, venue):
        return self.vm


def test_hyperliquid_tpsl_is_position_level_and_cancels_triggers():
    from app.venues.hyperliquid_live import HyperliquidTrader
    sent = {}

    class Ex:
        async def create_orders(self, orders):
            sent["orders"] = orders
            return [{"id": "11", "info": {"resting": {"oid": 11}}}, {"id": "12", "info": {"resting": {"oid": 12}}}]

        async def fetch_open_orders(self, symbol):
            return [{"id": "12", "reduceOnly": True, "triggerPrice": 90},
                    {"id": "99", "reduceOnly": True, "triggerPrice": 80},   # a leftover
                    {"id": "50", "reduceOnly": False, "triggerPrice": None}]

        async def cancel_orders(self, ids, symbol):
            sent["cancel"] = (ids, symbol)

    t = HyperliquidTrader.__new__(HyperliquidTrader)
    t.ex, t.hub = Ex(), _Hub(_VM("BTC/USDC:USDC"))
    refs = asyncio.run(t.set_tpsl("BTC", True, 0.5, 110.0, 90.0))
    o = sent["orders"][0]
    assert refs == {"oids": ["11", "12"]}
    assert o["side"] == "buy" and o["amount"] == 0 and o["params"]["grouping"] == "positionTpsl"
    assert o["params"]["takeProfit"]["triggerPrice"] == 110.0 and o["params"]["stopLoss"]["triggerPrice"] == 90.0
    asyncio.run(t.clear_tpsl("BTC", refs))
    assert sent["cancel"] == (["11", "12", "99"], "BTC/USDC:USDC")       # ours + leftover, never #50

    # what Hyperliquid really answers for a position TP/SL: "waitingForTrigger", no
    # order id (ccxt: {'status': ...}). That is accepted, not a failure: ids are read back.
    async def waiting(orders):
        return [{"id": None, "info": {"status": "waitingForTrigger"}},
                {"id": None, "info": {"status": "waitingForTrigger"}}]
    t.ex.create_orders = waiting
    assert asyncio.run(t.set_tpsl("BTC", True, 0.5, 110.0, 90.0)) == {"oids": ["12", "99"]}

    async def refused(orders):
        return [{"id": None, "info": {"status": "waitingForTrigger"}},
                {"id": None, "info": {"error": "Invalid TP/SL price."}}]
    t.ex.create_orders = refused
    sent.pop("cancel")
    with pytest.raises(RuntimeError, match="Invalid TP/SL price"):
        asyncio.run(t.set_tpsl("BTC", True, 0.5, 110.0, 90.0))
    assert "cancel" in sent                                              # the accepted half is taken back


def test_aster_tpsl_close_position_orders():
    from app.venues.aster_live import AsterTrader
    calls = []

    class Ex:
        def market(self, symbol):
            return {"id": "BTCUSDT"}

        def price_to_precision(self, symbol, px):
            return f"{px:.1f}"

    async def v3(path, method="GET", params=None):
        calls.append((path, method, params))
        if path == "v3/order" and method == "POST":
            return {"orderId": 100 + len(calls)}
        if path == "v3/openOrders":
            return [{"orderId": 102, "type": "STOP_MARKET", "closePosition": True},
                    {"orderId": 7, "type": "LIMIT", "closePosition": False, "reduceOnly": False}]
        return {}

    t = AsterTrader.__new__(AsterTrader)
    t.ex, t.hub, t.v3 = Ex(), _Hub(_VM("BTC/USDT:USDT")), v3
    refs = asyncio.run(t.set_tpsl("BTC", False, 1, 90.0, 110.0))        # a SHORT
    tp, sl = calls[0][2], calls[1][2]
    assert tp["type"] == "TAKE_PROFIT_MARKET" and tp["side"] == "BUY" and tp["stopPrice"] == "90.0"
    assert sl["type"] == "STOP_MARKET" and sl["side"] == "BUY" and sl["stopPrice"] == "110.0"
    assert all(x["closePosition"] == "true" and x["workingType"] == "MARK_PRICE" and "quantity" not in x
               for x in (tp, sl))
    assert len(refs["ids"]) == 2
    calls.clear()
    asyncio.run(t.clear_tpsl("BTC", refs))
    assert [c[2]["orderId"] for c in calls if c[1] == "DELETE"] == ["102"]  # the LIMIT order stays


def test_lighter_tpsl_reduce_only_triggers():
    from types import SimpleNamespace
    from app.venues import lighter_live
    made, cancelled = [], []

    class Signer:
        async def create_tp_order(self, *a, **k):
            made.append(("tp", a, k)); return None, None, None

        async def create_sl_order(self, *a, **k):
            made.append(("sl", a, k)); return None, None, None

        def create_auth_token_with_expiry(self, api_key_index=0):
            return "tok", None

        async def cancel_order(self, market, order_index, api_key_index=0):
            cancelled.append(order_index); return None, None, None

        class order_api:
            @staticmethod
            async def account_active_orders(authorization, account_index, market_id):
                return SimpleNamespace(orders=[
                    SimpleNamespace(order_index=5, reduce_only=True, trigger_price="90.0"),
                    SimpleNamespace(order_index=6, reduce_only=False, trigger_price="0")])

    t = lighter_live.LighterTrader.__new__(lighter_live.LighterTrader)
    t.signer, t.idx, t.account_index, t._coi = Signer(), 3, 42, 10
    t._market = lambda asset: {"id": 1, "size_dec": 4, "price_dec": 2, "min_base": 0, "symbol": "BTC"}
    refs = asyncio.run(t.set_tpsl("BTC", True, 0.25, 110.0, 90.0))       # a LONG
    (k1, a1, kw1), (k2, a2, kw2) = made
    assert (k1, k2) == ("tp", "sl")
    # market, coi, base, trigger, worst price, is_ask (closing a long sells), reduce_only
    assert a1 == (1, 11, 2500, 11000, 9900, True, True)
    assert a2 == (1, 12, 2500, 9000, 8100, True, True)
    assert refs["coi"] == [11, 12] and kw1["api_key_index"] == 3
    asyncio.run(t.clear_tpsl("BTC", refs))
    assert cancelled == [5]                                               # only the reduce-only trigger


def test_pacifica_tpsl_signed_payload():
    from app.venues.pacifica_live import PacificaTrader
    seen = {}

    class Ex:
        async def initialize_client(self): pass
        def market(self, symbol): return {"id": "BTC"}
        def price_to_precision(self, symbol, px): return f"{px:.0f}"
        def post_action_request(self, op, payload, params):
            seen["op"], seen["payload"] = op, payload
            return {"signed": True}
        async def privatePostPositionsTpsl(self, req):
            seen["req"] = req
            return {"success": True}

    t = PacificaTrader.__new__(PacificaTrader)
    t.ex, t.hub = Ex(), _Hub(_VM("BTC/USDC:USDC"))
    asyncio.run(t.set_tpsl("BTC", True, 0.1, 110000.0, 90000.0))     # a LONG
    pl = seen["payload"]
    assert seen["op"] == "set_position_tpsl" and seen["req"] == {"signed": True}
    assert pl["side"] == "ask"                                         # closing side, per Pacifica's SDK
    assert pl["take_profit"] == {"stop_price": "110000", "trigger_price_type": "mark_price"}
    assert pl["stop_loss"] == {"stop_price": "90000", "trigger_price_type": "mark_price"}
    assert "amount" not in pl["take_profit"] and "limit_price" not in pl["stop_loss"]   # full size, market
    asyncio.run(t.set_tpsl("BTC", False, 0.1, 90000.0, None))         # a SHORT, TP only
    assert seen["payload"]["side"] == "bid" and "stop_loss" not in seen["payload"]


def test_veranta_tpsl_checks_intent_before_signing(monkeypatch):
    from app.venues import veranta_api as V, veranta_live
    owner = "0x1111111111111111111111111111111111111111"
    puts, signed = [], []

    def intent(tp, sl, idx=3, trader=owner):
        return {"primaryType": "UpdateTpSlReq", "encodedIntent": "0xabc",
                "domain": {"chainId": V.CHAIN_ID, "verifyingContract": V.TRADING_ROUTER},
                "message": {"trader": trader, "_pairIndex": "0", "_index": str(idx),
                            "_newTp": str(round(tp * V.P10)), "_newSl": str(round(sl * V.P10))}}

    built = {}

    async def txb(http, path, **q):
        built.update(q)
        return built.get("_reply") or intent(float(q["takeProfit"]), float(q["stopLoss"]))

    class Http:
        async def put(self, url, json=None, headers=None):
            puts.append((url, json))
            return type("R", (), {"status_code": 200, "text": "ok"})()

    class Key:
        def sign(self, i): signed.append(i); return "0xsig"

    async def trades(pair=None):
        return [{"index": 3, "closing": False}]

    monkeypatch.setattr(V, "txb", txb)
    t = veranta_live.VerantaTrader.__new__(veranta_live.VerantaTrader)
    t.owner, t.http, t.key, t._lock = owner, Http(), Key(), asyncio.Lock()
    t.trades = trades
    p = {"index": 0}
    asyncio.run(t._update_tpsl(p, {"index": 3}, 110000.0, 90000.0))
    url, body = puts[0]
    assert url.endswith(f"/core/price-triggers/global-tp-{owner}-0-3")
    assert body == {"userIntent": "0xabc", "signedMessage": "0xsig"}
    assert built["takeProfit"] == "110000" and built["stopLoss"] == "90000"
    # Veranta answering with a different SL (or trader, or slot) is refused unsigned
    for bad in (intent(110000.0, 80000.0), intent(110000.0, 90000.0, idx=4),
                intent(110000.0, 90000.0, trader="0x2222222222222222222222222222222222222222")):
        built["_reply"] = bad
        n = len(signed)
        with pytest.raises(V.VerantaError):
            asyncio.run(t._update_tpsl(p, {"index": 3}, 110000.0, 90000.0))
        assert len(signed) == n


def test_outside_close_recorded_after_confirmation(monkeypatch):
    """A TP that fired on the exchange: seen twice -> real fill recorded, labelled tp."""
    from types import SimpleNamespace as NS
    from app import history, outside, tpsl
    from app.config import settings
    from app.db import db
    monkeypatch.setattr(type(settings), "live", property(lambda s: True), raising=False)
    uid = 777
    db.x("INSERT INTO orders(user_id, job_id, venue, asset, side, size, notional, avg_px, fee, builder_fee, "
         "reduce_only, status, venue_ref, error, created_at, leverage) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
         (uid, "j1", "hyperliquid", "SOL", "buy", 2.0, 200.0, 100.0, 0.1, 0, 0, "filled", "o1", None, 1000.0, 5))
    tpsl.save(uid, "hyperliquid", "SOL", "long", 110.0, 90.0, {})

    class Trader:
        async def fills_since(self, asset, since):
            return [{"side": "buy", "size": 2, "px": 100, "fee": 0.1, "ref": "o1", "t": 1000},   # our own open
                    {"side": "sell", "size": 2, "px": 110.2, "fee": 0.09, "ref": "tp9", "t": 2000}]

    acc = NS(hub=NS(market=lambda a, v: NS(qty_step=0.01), mark=lambda a, v: 111.0),
             driver=lambda v: NS(trader=lambda u: Trader()))
    states = {"hyperliquid": NS(error=None, exists=True, positions=[])}   # the exchange has no SOL anymore
    clock = [5000.0]
    monkeypatch.setattr(outside.time, "time", lambda: clock[0])
    user = {"id": uid}
    assert asyncio.run(outside.sync(acc, set(), user, states)) == 0        # first sighting: wait
    clock[0] += 40
    assert asyncio.run(outside.sync(acc, {uid}, user, states)) == 0        # a job running: skip
    clock[0] += 40
    assert asyncio.run(outside.sync(acc, set(), user, states)) == 0        # needs a fresh sighting after the skip
    clock[0] += 40
    assert asyncio.run(outside.sync(acc, set(), user, states)) == 1
    closed, _, lots = history.build(db.q("SELECT * FROM orders WHERE user_id=?", (uid,)))
    assert not lots and closed[-1]["how"] == "tp" and closed[-1]["exit"] == pytest.approx(110.2)
    assert not closed[-1]["estimated"] and tpsl.get(uid, "hyperliquid", "SOL") is None
    clock[0] += 40
    assert asyncio.run(outside.sync(acc, set(), user, states)) == 0        # nothing left to record


def test_outside_close_estimate_when_no_fills(monkeypatch):
    from types import SimpleNamespace as NS
    from app import history, outside, tpsl
    from app.config import settings
    from app.db import db
    monkeypatch.setattr(type(settings), "live", property(lambda s: True), raising=False)
    uid = 778
    db.x("INSERT INTO orders(user_id, job_id, venue, asset, side, size, notional, avg_px, fee, builder_fee, "
         "reduce_only, status, venue_ref, error, created_at, leverage) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
         (uid, "j2", "lighter", "ETH", "sell", 1.0, 3000.0, 3000.0, 0, 0, 0, "filled", "o2", None, 1000.0, 10))
    tpsl.save(uid, "lighter", "ETH", "short", 2700.0, 3150.0, {})
    acc = NS(hub=NS(market=lambda a, v: NS(qty_step=0.001), mark=lambda a, v: 3160.0),
             driver=lambda v: NS(trader=lambda u: NS()))                    # no fills reader
    states = {"lighter": NS(error=None, exists=True, positions=[])}
    clock = [9000.0]
    monkeypatch.setattr(outside.time, "time", lambda: clock[0])
    asyncio.run(outside.sync(acc, set(), {"id": uid}, states))
    clock[0] += 40
    assert asyncio.run(outside.sync(acc, set(), {"id": uid}, states)) == 1
    c = history.build(db.q("SELECT * FROM orders WHERE user_id=?", (uid,)))[0][-1]
    assert c["how"] == "sl" and c["estimated"] and c["exit"] == 3150.0       # nearest level to the price


def test_arcus_position_tpsl_legs_signed_op4(monkeypatch):
    import json as _json
    from types import SimpleNamespace as NS
    from app.venues import arcus_api as A, arcus_live
    m = {"marketId": 1, "tickSize": "0.1", "stepSize": "0.00000001", "baseAsset": "BTC",
         "tickTiers": [{"tick": "0.1"}]}
    sent = {}

    async def signed_batch(http, key, body, ts, address):
        sent["body"], sent["ts"] = body, ts
        return 202, {"responses": [{"orderId": "a1", "status": "ACCEPTED"}, {"orderId": "a2", "status": "ACCEPTED"}]}

    monkeypatch.setattr(A, "signed_batch", signed_batch)
    key, _ = A.ArcusKey.new()

    class Src:
        by_id = {1: m}
        async def _markets(self): pass

    t = arcus_live.ArcusTrader.__new__(arcus_live.ArcusTrader)
    t.hub = NS(market=lambda a, v: NS(native="1"), ex={"arcus": Src()})
    t.owner, t.key, t.http, t._lock = "0xabc0000000000000000000000000000000000001", key, None, asyncio.Lock()
    monkeypatch.setattr(type(t), "src", property(lambda s: Src()), raising=False)
    refs = asyncio.run(t.set_tpsl("BTC", True, 0.01, 110000.0, 90000.0))          # a LONG
    b = sent["body"]
    assert b["grouping"] == "positionTpsl" and refs == {"ids": ["a1", "a2"]}
    tp, sl = b["orders"]
    assert (tp["tpslType"], tp["stopPrice"], sl["tpslType"], sl["stopPrice"]) == ("TAKE_PROFIT", "110000", "STOP_LOSS", "90000")
    for o in (tp, sl):
        assert o["orderSide"] == "SELL" and o["quantity"] == "0" and o["reduceOnly"] is True
        assert o["orderType"] == "MARKET" and o["timestamp"] == sent["ts"]
        assert abs(float(o["price"]) / float(o["stopPrice"]) - 1) < 0.10          # Arcus's 10% bound
        payload = A.order_payload(t.owner, m, "sell", A.Decimal(o["price"]), A.Decimal(0), True,
                                  int(o["goodTilTime"]), o["timestamp"], o["clientId"], op=4)
        assert '"op":4' in payload and '"q":0' in payload and '"r":1' in payload
        key.sk.public_key().verify(bytes.fromhex(o["signature"]), payload.encode())   # raises if wrong
    # a rejected leg is an error, not a silent half TP/SL
    async def rejecting(http, key, body, ts, address):
        return 200, {"responses": [{"orderId": "a1", "status": "ACCEPTED"},
                                   {"status": "ERROR", "error": "POSITION_TPSL_ALREADY_EXISTS"}]}
    monkeypatch.setattr(A, "signed_batch", rejecting)
    cleared = []
    async def clear(asset, refs=None): cleared.append(asset)
    t.clear_tpsl = clear
    with pytest.raises(RuntimeError, match="ALREADY_EXISTS"):
        asyncio.run(t.set_tpsl("BTC", True, 0.01, 110000.0, 90000.0))
    assert cleared == ["BTC"]                                                # the accepted leg is rolled back
    assert A.cancel_payload(t.owner, m, "ff01", 5) == \
        '{"ad":"0xabc0000000000000000000000000000000000001","ai":0,"ct":5,"id":"ff01","m":1,"op":2,"v":1}'


def test_risex_tpsl_signed_by_trading_key(monkeypatch):
    from types import SimpleNamespace as NS
    from eth_account import Account
    from app.venues import risex_api as R, risex_live
    posts = []

    async def post(http, path, body, base=None):
        posts.append((path, body))
        return {"order_id": f"u{len(posts)}"} if path == "/v1/orders/tpsl" else {"success": True}

    monkeypatch.setattr(R, "post", post)
    dom = {"name": "RISEx", "version": "1", "chainId": R.CHAIN_ID,
           "verifyingContract": "0x0000000000000000000000000000000000000abc"}

    class Venue:
        async def config(self): return dom, {"operator_hub": "0x00000000000000000000000000000000000000f1"}

    class Src:
        by_id = {7: {"market_id": "7"}}
        async def _markets(self): pass

    signer, _ = R.Signer.new()
    t = risex_live.RisexTrader.__new__(risex_live.RisexTrader)
    t.v, t.http, t.signer = Venue(), None, signer
    t.owner = "0x1111111111111111111111111111111111111111"
    t.hub = NS(market=lambda a, v: NS(native="7"), ex={"risex": Src()})
    monkeypatch.setattr(type(t), "src", property(lambda s: Src()), raising=False)
    refs = asyncio.run(t.set_tpsl("BTC", True, 0.01, 110000.0, 90000.0))       # a LONG
    assert refs == {"ids": ["u1", "u2"]}
    (p1, tp), (p2, sl) = posts
    assert p1 == p2 == "/v1/orders/tpsl"
    assert (tp["stop_type"], tp["stop_price"], sl["stop_type"], sl["stop_price"]) == \
        ("TAKE_PROFIT", "110000", "STOP_LOSS", "90000")
    for b in (tp, sl):
        assert b["side"] == "SELL" and b["size_percent_bps"] == 10000 and b["order_type"] == "MARKET"
        assert b["stop_price_option"] == "MARK_PRICE" and b["tif"] == "IOC" and b["signer"] == signer.address
        msg = {k: v for k, v in b.items() if k not in ("signer", "signature")}
        assert R.recover(R.place_tpsl_td(dom, msg), b["signature"]) == signer.address
    td = R.place_tpsl_td(dom, {k: v for k, v in tp.items() if k not in ("signer", "signature")})["message"]
    assert (td["side"], td["stopType"], td["orderType"], td["stopPriceOption"], td["tif"]) == (1, 0, 0, 1, 3)
    posts.clear()
    asyncio.run(t.clear_tpsl("BTC"))
    path, b = posts[0]
    assert path == "/v1/orders/tpsl/cancel-all" and b["market_id"] == "7"
    assert R.recover(R.cancel_all_tpsl_td(dom, t.owner, 7, b["deadline"]), b["signature"]) == signer.address
    # the wallet's one-time executor allowance
    wallet = Account.create()
    td = R.permit_single_td(dom, wallet.address, "0x00000000000000000000000000000000000000f1",
                            R.TPSL_BUDGET_USD * 10 ** 18, 2_000_000_000, 5, 3)
    from eth_account.messages import encode_typed_data
    sig = wallet.sign_message(encode_typed_data(full_message=R.full(td))).signature.hex()
    assert R.recover(td, sig) == wallet.address and td["message"]["budget"] < 2 ** 96


def test_perpl_tpsl_trigger_orders(monkeypatch):
    from types import SimpleNamespace as NS
    from app.venues import perpl_api as P, perpl_live
    sent = []
    m = {"id": 3, "config": {"price_decimals": 1, "size_decimals": 4}, "order_ttl_blocks": 20}

    t = perpl_live.PerplTrader.__new__(perpl_live.PerplTrader)
    t._lock, t._rq = asyncio.Lock(), 0
    t.hub = NS(market=lambda a, v: NS(native="3"))
    src = NS(by_id={3: m}, head_block=lambda: _ret(1000))
    monkeypatch.setattr(type(t), "src", property(lambda s: src))

    async def account(): return {"id": 9, "lfr": 41}
    async def positions(): return [{"mkt": 3, "pid": 555, "s": 2500, "sd": 2}]      # a SHORT
    async def post(specs):
        sent.append(specs)
        return [{"rq": s["rq"]} for s in specs]
    t.account, t.positions, t._post = account, positions, post
    refs = asyncio.run(t.set_tpsl("ETH", False, 0.25, 2700.0, 3150.0))
    tp, sl = sent[0]
    assert refs == {"rq": [42, 43]}
    for o in (tp, sl):
        assert o["t"] == P.CLOSE_SHORT and o["lp"] == 555 and o["s"] == 2500 and o["lb"] == 0 and o["p"] == 0
    assert (tp["tp"], tp["tpc"]) == (27000, P.LTE_MARK)        # short TP: price falls to it
    assert (sl["tp"], sl["tpc"]) == (31500, P.GTE_MARK)        # short SL: price rises to it


async def _ret(v):
    return v


def test_fills_readers_normalise(monkeypatch):
    """Perpl / Arcus / RISEx / Lighter fills -> {side, size, px, fee, ref, t}, this market only."""
    from types import SimpleNamespace as NS
    from app.venues import arcus_api as A, arcus_live, lighter_live, perpl_api as P, perpl_live, \
        risex_api as R, risex_live
    # Perpl: t 3 CloseLong = a sell; times in ms; other markets ignored
    m = {"id": 3, "config": {"price_decimals": 1, "size_decimals": 4}}
    t = perpl_live.PerplTrader.__new__(perpl_live.PerplTrader)
    t.hub, t.key, t.http = NS(market=lambda a, v: NS(native="3")), None, None
    monkeypatch.setattr(type(t), "src", property(lambda s: NS(by_id={3: m})))

    async def p_signed(http, key, method, path, body=None):
        return {"d": [{"mkt": 3, "oid": 7, "t": P.CLOSE_LONG, "p": 31000, "s": 2500, "f": "120000", "at": {"t": 2_000_000}},
                      {"mkt": 4, "oid": 8, "t": P.OPEN_LONG, "p": 1, "s": 1, "f": "0", "at": {"t": 2_000_000}}]}
    monkeypatch.setattr(P, "signed", p_signed)
    f = asyncio.run(t.fills_since("ETH", 1000))
    assert f == [{"side": "sell", "size": 0.25, "px": 3100.0, "fee": P.amount("120000"), "ref": "7", "t": 2000.0}]
    # Arcus: createdAt in microseconds, side BUY/SELL
    a = arcus_live.ArcusTrader.__new__(arcus_live.ArcusTrader)
    a.hub, a.http, a.owner = NS(market=lambda x, v: NS(native="1")), None, "0xabc"

    async def a_get(http, path, params=None):
        assert path == "/v1/fills" and params["from"] == 1_000_000_000
        return {"fills": [{"marketId": 1, "side": "SELL", "size": "0.5", "price": "100.5", "fee": "0.02",
                           "orderId": "o1", "createdAt": 1_500_000_000},
                          {"marketId": 2, "side": "BUY", "size": "1", "price": "1", "fee": "0", "orderId": "x", "createdAt": 1}]}
    monkeypatch.setattr(A, "get", a_get)
    assert asyncio.run(a.fills_since("BTC", 1000)) == \
        [{"side": "sell", "size": 0.5, "px": 100.5, "fee": 0.02, "ref": "o1", "t": 1500.0}]
    # RISEx: is_liquidation carried through
    r = risex_live.RisexTrader.__new__(risex_live.RisexTrader)
    r.http, r.owner = None, "0xabc"

    async def mid(asset): return 7
    r._market_id = mid

    async def r_get(http, path, params=None):
        return {"trades": [{"market_id": "7", "side": "BUY", "size": "2", "price": "50", "fee": "0.03",
                            "order_id": "q", "time": 1_800_000_000_000_000_000, "is_liquidation": True}]}
    monkeypatch.setattr(R, "get", r_get)
    assert asyncio.run(r.fills_since("SOL", 1_700_000_000)) == [{"side": "buy", "size": 2.0, "px": 50.0, "fee": 0.03,
                                                         "ref": "q", "t": 1.8e9, "liquidation": True}]
    # Lighter: our account on the ask side = a sell
    l = lighter_live.LighterTrader.__new__(lighter_live.LighterTrader)
    l.account_index, l.idx = 42, 3
    l._market = lambda asset: {"id": 1}

    class OrderApi:
        @staticmethod
        async def trades(**k):
            assert k["account_index"] == 42 and k["market_id"] == 1
            return NS(trades=[NS(timestamp=1_800_000_000_000, ask_account_id=42, bid_account_id=9, size="0.1",
                                 price="3000", ask_id=55, bid_id=56)])
    l.signer = NS(create_auth_token_with_expiry=lambda api_key_index=0: ("tok", None), order_api=OrderApi)
    assert asyncio.run(l.fills_since("ETH", 1_700_000_000)) == \
        [{"side": "sell", "size": 0.1, "px": 3000.0, "fee": 0.0, "ref": "55", "t": 1.8e9}]
