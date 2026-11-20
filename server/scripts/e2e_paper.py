"""End-to-end paper-mode check, acting as the browser + embedded wallet.

    APP_MODE=paper PAPER_TIME_SCALE=0.05 .venv/bin/uvicorn app.main:app --port 8000
    .venv/bin/python scripts/e2e_paper.py [http://localhost:8000]

Logs in with a throwaway key, takes test cash, then opens positions routed by
the engine (and forced onto each other venue), closes one, sweeps cash back.
"""

import sys
import time

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000") + "/api"
DOMAIN_TYPES = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}]
wallet = Account.create()
c = httpx.Client(timeout=60)


def call(method, path, **kw):
    r = c.request(method, BASE + path, **kw)
    if r.status_code >= 400:
        raise SystemExit(f"{method} {path} -> {r.status_code} {r.text}")
    return r.json()


def sign(req):
    if req["kind"] == "message":
        return wallet.sign_message(encode_defunct(text=req["message"])).signature.hex()
    td = req["typed_data"]
    full = {**td, "types": {**td["types"], "EIP712Domain": DOMAIN_TYPES}}
    return wallet.sign_message(encode_typed_data(full_message=full)).signature.hex()


def drive(job):
    """The browser's job driver: perform wallet actions until the job ends."""
    seen = set()
    while job["status"] in ("running", "action_required"):
        if job["status"] == "action_required" and job["id"] + str(job["action"]) not in seen:
            seen.add(job["id"] + str(job["action"]))
            a = job["action"]
            assert a["kind"] == "sign", a
            print("   wallet signs:", [r["label"] for r in a["requests"]])
            call("POST", f"/jobs/{job['id']}/action",
                 json={"results": {r["id"]: "0x" + sign(r).removeprefix("0x") for r in a["requests"]}})
        time.sleep(0.4)
        job = call("GET", f"/jobs/{job['id']}")
    for s in job["steps"]:
        print(f"   [{s['status']}] {s['label']} — {s['detail']}")
    if job["status"] != "done":
        raise SystemExit(f"job failed: {job['error']}")
    return job


def show_portfolio(tag):
    p = call("GET", "/portfolio")
    print(f"\n== {tag}: equity ${p['equity']:,.2f}  cash ${p['cash']:,.2f}  uPnL ${p['upnl']:,.4f}")
    for v, s in p["venues"].items():
        if s["exists"]:
            print(f"   {s['name']:<12} equity ${s['equity']:,.2f}  free ${s['free']:,.2f}  ({s['status']})")
    for pos in p["positions"]:
        print(f"   pos {pos['side']} {pos['asset']} {pos['size']:.6g} @ {pos['entry']:,.6g} on {pos['venue']}")
    return p


msg = call("POST", "/auth/nonce", json={"address": wallet.address})["message"]
tok = call("POST", "/auth/login", json={"address": wallet.address, "email": "e2e@example.com",
                                        "signature": sign({"kind": "message", "message": msg})})
c.headers["authorization"] = "Bearer " + tok["token"]
print("logged in as", wallet.address)
call("POST", "/paper/faucet", json={"amount": 500})
show_portfolio("after faucet")

q = call("POST", "/quote", json={"asset": "BTC", "side": "buy", "margin": 50, "leverage": 5})
print("\nquote BTC long $50 x5, best:", q["best"])
for r in q["routes"]:
    print(f"   {r['venue']:<12} feasible={r['feasible']!s:<5} px={r['price'] or 0:,.1f} "
          f"cost=${r['total_cost']:.3f} funding8h=${r['funding_cost']:.4f} eta={r['eta_s']:.0f}s "
          f"rail={(r['rail'] or {}).get('rail')} fee=${(r['rail'] or {}).get('fee', 0):.3f} "
          f"{r['reason'] or ''} {r['tags']}")

print("\n-> trade BTC on best route")
drive(call("POST", "/trade", json={"asset": "BTC", "side": "buy", "margin": 50, "leverage": 5}))
print("\n-> add to BTC (should stay on same venue, instant)")
drive(call("POST", "/trade", json={"asset": "BTC", "side": "buy", "margin": 20, "leverage": 5}))
for venue, asset in [("lighter", "ETH"), ("aster", "SOL"), ("pacifica", "HYPE")]:
    print(f"\n-> short {asset} forced onto {venue}")
    drive(call("POST", "/trade", json={"asset": asset, "side": "sell", "margin": 30,
                                       "leverage": 3, "venue": venue}))
p = show_portfolio("after trades")

print("\n-> close BTC")
btc = next(x for x in p["positions"] if x["asset"] == "BTC")
print("  ", drive(call("POST", "/close", json={"venue": btc["venue"], "asset": "BTC"}))["result"])
print("\n-> withdraw all free collateral to cash")
drive(call("POST", "/withdraw", json={}))
show_portfolio("final")
act = call("GET", "/activity")
print(f"\n{len(act['moves'])} moves, {len(act['orders'])} orders recorded")

# ---- concurrency: 4 simultaneous trades, cash for ~2 -----------------------
print("\n== concurrency: $100 cash, 4 x $40 trades fired at once on 4 venues")
wallet = Account.create()
c.headers.pop("authorization", None)
msg = call("POST", "/auth/nonce", json={"address": wallet.address})["message"]
tok = call("POST", "/auth/login", json={"address": wallet.address,
                                        "signature": sign({"kind": "message", "message": msg})})
c.headers["authorization"] = "Bearer " + tok["token"]
call("POST", "/paper/faucet", json={"amount": 100})
jobs = [call("POST", "/trade", json={"asset": "BTC", "side": "buy", "margin": 40, "leverage": 2,
                                     "venue": v})
        for v in ("hyperliquid", "lighter", "pacifica", "aster")]
import threading  # noqa: E402
results = {}


def run(j):
    try:
        results[j["id"]] = drive(j)["status"]
    except SystemExit as e:
        results[j["id"]] = str(e)


ts = [threading.Thread(target=run, args=(j,)) for j in jobs]
[t.start() for t in ts]
[t.join() for t in ts]
ok = sum(1 for v in results.values() if v == "done")
p = show_portfolio("after concurrent trades")
print(f"   {ok} filled, {len(jobs) - ok} rejected; cash ${p['cash']:.2f}")
assert p["cash"] >= -1e-6, "cash went negative"
assert ok <= 2, "more trades funded than cash allows"
print("   OK: no double spend")

# ---- venue balance: trade on Lighter using money left on Hyperliquid ---------
print("\n== venue balance: $60 cash, $45 parked on Hyperliquid, then a $30 Lighter trade")
wallet = Account.create()
c.headers.pop("authorization", None)
msg = call("POST", "/auth/nonce", json={"address": wallet.address})["message"]
tok = call("POST", "/auth/login", json={"address": wallet.address,
                                        "signature": sign({"kind": "message", "message": msg})})
c.headers["authorization"] = "Bearer " + tok["token"]
call("POST", "/paper/faucet", json={"amount": 60})
drive(call("POST", "/trade", json={"asset": "BTC", "side": "buy", "margin": 42, "leverage": 1,
                                   "venue": "hyperliquid"}))
drive(call("POST", "/close", json={"venue": "hyperliquid", "asset": "BTC"}))
p = show_portfolio("after HL round trip")
q = call("POST", "/quote", json={"asset": "ETH", "side": "buy", "margin": 30, "leverage": 2,
                                 "venue": "lighter"})
lr = next(r for r in q["routes"] if r["venue"] == "lighter")
print("   lighter route:", lr["feasible"], lr["reason"], "sources:",
      [(s["name"], s["send"]) for s in lr.get("sources", [])])
assert lr["feasible"] and lr["sources"], "should pull from Hyperliquid"
job = drive(call("POST", "/trade", json={"asset": "ETH", "side": "buy", "margin": 30,
                                         "leverage": 2, "venue": "lighter"}))
assert any(s["id"].startswith("pull_") and s["status"] == "done" for s in job["steps"])
p = show_portfolio("after Lighter trade")
assert p["cash"] >= -1e-6
print("   OK: Lighter trade funded with Hyperliquid's free balance")
