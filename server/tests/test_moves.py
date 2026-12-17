"""A transfer always ends in a definite state (cash.leg, cash.close_failed,
cash.Reconciler, VenueDriver.wallet_to_cash). Offline: no network."""

import os
import tempfile

os.environ.setdefault("DB_PATH", tempfile.mktemp(suffix=".db"))
os.environ.setdefault("APP_MODE", "paper")

import asyncio  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from app import cash  # noqa: E402
from app.db import db  # noqa: E402
from app.venues import driver as D  # noqa: E402

_n = [0]


def _user() -> dict:
    _n[0] += 1
    addr = f"0x{_n[0]:040x}"
    uid = db.x("INSERT INTO users(address, email, created_at) VALUES (?,?,?)", (addr, None, time.time()))
    return {"id": uid, "address": addr}


def _move(user, src="pacifica", dst="cash", amount=5.11, fee=1.03, rail="pacifica_exit", age=120, **meta):
    mid = cash.open_move(user["id"], src, dst, amount, fee, rail, "job-gone", **meta)
    db.x("UPDATE moves SET created_at=? WHERE id=?", (time.time() - age, mid))
    return mid


def _status(mid) -> str:
    return db.one("SELECT status FROM moves WHERE id=?", (mid,))["status"]


class FakeDriver:
    def __init__(self, parked=0.0):
        self._p = parked

    async def parked(self, user, max_age_s=30):
        return self._p


class FakeAcc:
    def __init__(self, parked=0.0, cash_bal=0.0):
        self.drv, self.cash_bal = FakeDriver(parked), cash_bal

    def venues(self):
        return ["pacifica", "arcus", "hyperliquid"]

    def driver(self, v):
        return self.drv

    async def cash(self, user):
        return self.cash_bal


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(cash, "settings", SimpleNamespace(live=True, relay_api="x"))


def _relay(monkeypatch, answer):
    async def status(_rid):
        return answer
    monkeypatch.setattr(cash, "relay_status", status)


# the real record that stayed "moving" for days: Pacifica paid out to the Solana
# wallet, a bridge quote was taken, and the wallet's transaction was never sent
STUCK_43 = dict(receive=4.08, cash_before=4.878691, sent=True, sent_at=1.0, pacifica_withdraw=5.11,
                pacifica_paid_s=48.4, solana_usdc=4.11, relay_request_id="0xabc")


def test_leg_inferred_for_moves_written_before_legs_were_recorded():
    assert cash.leg(STUCK_43) == "wallet"
    assert cash.leg({**STUCK_43, "solana_exit_sig": "5h..."}) == "bridge"
    assert cash.leg({"sent": True, "pacifica_withdraw": 5}) == "out"            # payout not landed yet
    assert cash.leg({"sent": True, "relay_request_id": "0x1"}) == "out"        # one-hop exit (Hyperliquid)
    assert cash.leg({"relay_request_id": "0x1"}) is None                       # quoted, nothing sent
    assert cash.leg({"sent": True, "leg": "bridge", "pacifica_withdraw": 5}) == "bridge"


def test_in_transit_counts_only_money_in_flight():
    u = _user()
    _move(u, **STUCK_43)                                                       # at rest in the wallet
    assert cash.in_transit(u["id"]) == 0
    _move(u, sent=True, leg="out", receive=3.0)
    _move(u, sent=True, leg="bridge", receive=2.0, relay_request_id="0x2")
    _move(u, receive=9.0)                                                      # never sent
    assert cash.in_transit(u["id"]) == pytest.approx(5.0)


def test_close_failed_settles_by_where_the_money_is():
    u = _user()
    never, resting, flying = _move(u, receive=1), _move(u, **STUCK_43), _move(u, sent=True, leg="out", receive=1)
    assert cash.close_failed(never) == "cancelled"
    assert cash.close_failed(resting) == "parked"
    assert cash.close_failed(flying) is None and _status(flying) == "pending"
    cash.update_move(flying, "refunded")
    assert cash.close_failed(flying) is None and _status(flying) == "refunded"   # never rewrites an ended move


def test_reconciler_parks_the_real_stuck_move(live, monkeypatch):
    _relay(monkeypatch, "waiting")                # Relay will say "waiting" forever: nothing was paid in
    u, r = _user(), cash.Reconciler(FakeAcc())
    mid = _move(u, **STUCK_43)
    asyncio.run(r.sweep(set()))
    assert _status(mid) == "parked" and cash.in_transit(u["id"]) == 0


def test_reconciler_follows_the_bridge(live, monkeypatch):
    u, r = _user(), cash.Reconciler(FakeAcc())
    for answer, want in (("success", "done"), ("refund", "refunded"), ("failure", "refunded")):
        _relay(monkeypatch, answer)
        mid = _move(u, sent=True, leg="bridge", relay_request_id="0x9", receive=4.0)
        asyncio.run(r.sweep(set()))
        assert _status(mid) == want


def test_reconciler_bridge_request_never_paid_into(live, monkeypatch):
    """The wallet's transaction was broadcast but failed on-chain: Relay never sees
    it. Once the money shows in the wallet again, the move is parked; until then
    it stays open."""
    _relay(monkeypatch, "waiting")
    u = _user()
    old = dict(sent=True, sent_at=time.time() - 3600, leg="bridge", relay_request_id="0x9", receive=4.0)
    gone, back = _move(u, **old), _move(u, **old)
    asyncio.run(cash.Reconciler(FakeAcc(parked=0.0)).sweep(set()))
    assert _status(gone) == "pending"
    db.x("UPDATE moves SET status='done' WHERE id=?", (gone,))
    asyncio.run(cash.Reconciler(FakeAcc(parked=4.0)).sweep(set()))
    assert _status(back) == "parked"
    fresh = _move(u, **{**old, "sent_at": time.time() - 60})                   # too soon to conclude
    asyncio.run(cash.Reconciler(FakeAcc(parked=4.0)).sweep(set()))
    assert _status(fresh) == "pending"


def test_reconciler_payout_lands_after_the_job_gave_up(live, monkeypatch):
    _relay(monkeypatch, "pending")              # for older rows in the table; these moves have no bridge request
    u = _user()
    waiting = _move(u, sent=True, leg="out", receive=4.0, cash_before=1.0, pacifica_withdraw=5.0)
    asyncio.run(cash.Reconciler(FakeAcc(parked=0.0, cash_bal=1.0)).sweep(set()))
    assert _status(waiting) == "pending"                                       # still paying out
    asyncio.run(cash.Reconciler(FakeAcc(parked=4.0, cash_bal=1.0)).sweep(set()))
    assert _status(waiting) == "parked"
    direct = _move(u, src="hyperliquid", rail="hyperliquid_exit", sent=True, leg="out", receive=4.0, cash_before=1.0)
    asyncio.run(cash.Reconciler(FakeAcc(parked=0.0, cash_bal=5.0)).sweep(set()))
    assert _status(direct) == "done"                                           # went straight to cash


def test_reconciler_cancels_unsent_moves_of_dead_jobs_only(live, monkeypatch):
    _relay(monkeypatch, "pending")
    u, r = _user(), cash.Reconciler(FakeAcc())
    dead, alive = _move(u, receive=1.0), _move(u, receive=1.0)
    db.x("UPDATE moves SET ref='job-alive' WHERE id=?", (alive,))
    asyncio.run(r.sweep({"job-alive"}))
    assert _status(dead) == "cancelled" and _status(alive) == "pending"


def test_stuck_is_only_for_money_truly_unaccounted(live, monkeypatch):
    _relay(monkeypatch, "pending")
    u = _user()
    mid = _move(u, age=7200, sent=True, leg="bridge", relay_request_id="0x9", receive=4.0)
    asyncio.run(cash.Reconciler(FakeAcc()).sweep(set()))
    assert _status(mid) == "stuck" and cash.in_transit(u["id"]) == pytest.approx(4.0)
    _relay(monkeypatch, "success")                                             # still watched: it can end
    asyncio.run(cash.Reconciler(FakeAcc()).sweep(set()))
    assert _status(mid) == "done"


# ---- the second hop, shared by every exchange with a Midway -------------------
class FakeChain:
    name = "Robinhood Chain"

    def __init__(self, units):
        self.units = units

    async def token_units(self, token, addr):
        return self.units

    async def ensure_gas(self, addr):
        return None

    async def relay_exit_quote(self, token, addr, units):
        return {"requestId": "0xreq", "steps": [], "details": {"currencyOut": {"amountFormatted": "4.05"}}}


class FakeJob:
    def __init__(self, fail=None):
        self.fail, self.asked = fail, []

    async def ask(self, action):
        self.asked.append(action)
        if self.fail:
            raise self.fail
        return {"hashes": ["0xhash"]}


def _driver(units):
    d = D.VenueDriver(hub=None)
    d.midway = D.Midway(FakeChain(units), "0xtoken", 6, "USDG")

    async def arrived(user, ctx, timeout_s):
        cash.update_move(ctx.move_id, "done")
    d.wait_cash = arrived
    return d


def _meta(mid) -> dict:
    return json.loads(db.one("SELECT meta FROM moves WHERE id=?", (mid,))["meta"])


def test_second_hop_records_each_step(monkeypatch):
    monkeypatch.setattr(D.rails, "relay_transactions", lambda q: [{"to": "0xdep"}])
    _relay(monkeypatch, "success")
    u, d = _user(), _driver(4_100_000)
    mid = _move(u, src="arcus", rail="arcus_exit", receive=4.0)
    ctx = D.FundCtx(mid, None, 4.0, 0.0, 1.0)
    ctx.sent(arcus_withdrawal_id="w1")
    assert cash.leg(_meta(mid)) == "out" and cash.in_transit(u["id"]) == pytest.approx(4.0)
    out = asyncio.run(d.wallet_to_cash(FakeJob(), u, ctx, 4_100_000, time.time()))
    m = _meta(mid)
    assert m["leg"] == "bridge" and m["relay_request_id"] == "0xreq" and m["exit_tx"] == ["0xhash"]
    assert m["wallet_amount"] == pytest.approx(4.1) and "4.05" in out and _status(mid) == "done"


def test_second_hop_that_stops_leaves_the_move_parked(monkeypatch):
    """What happened on 15 Dec, on any exchange: the payout landed and the wallet
    never sent the second transaction. The move ends as parked, nothing is 'moving',
    and the unused bridge quote is not tied to it."""
    monkeypatch.setattr(D.rails, "relay_transactions", lambda q: [{"to": "0xdep"}])
    u, d = _user(), _driver(4_100_000)
    mid = _move(u, src="arcus", rail="arcus_exit", receive=4.0)
    ctx = D.FundCtx(mid, None, 4.0, 0.0, 1.0)
    ctx.sent(arcus_withdrawal_id="w1")
    with pytest.raises(D.DepositFailed):
        asyncio.run(d.wallet_to_cash(FakeJob(fail=D.DepositFailed("wallet: timed out")), u, ctx,
                                     4_100_000, time.time()))
    assert _meta(mid)["leg"] == "wallet" and "relay_request_id" not in _meta(mid)
    assert cash.in_transit(u["id"]) == 0                       # already not "moving", before anything settles it
    assert cash.close_failed(mid) == "parked"
    assert asyncio.run(d.parked(u, max_age_s=0)) == pytest.approx(4.1)   # and it shows where it is


def test_sweeping_parked_money_that_fails_changes_nothing(monkeypatch):
    monkeypatch.setattr(D.rails, "relay_transactions", lambda q: [{"to": "0xdep"}])
    u, d = _user(), _driver(4_100_000)
    mid = _move(u, src="arcus", rail="arcus_wallet_exit", receive=4.05)
    with pytest.raises(D.DepositFailed):
        asyncio.run(d.withdraw_parked(FakeJob(fail=D.DepositFailed("no")), u, D.FundCtx(mid, None, 4.05, 0.0, 1.0)))
    assert cash.close_failed(mid) == "cancelled"               # the money never left the wallet
    with pytest.raises(D.DepositFailed):                       # dust is not worth a transfer
        asyncio.run(_driver(500_000).withdraw_parked(FakeJob(), u, D.FundCtx(mid, None, 0.5, 0.0, 1.0)))
