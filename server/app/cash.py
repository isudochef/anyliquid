"""Cash management: the one balance the user sees.

Where the money is, at any moment, is exactly one of:

  cash        USDC in the user's own hub wallet on Arbitrum (live) or the cash
              ledger (paper). Spendable.
  reserved    part of cash earmarked by a running job that has not sent its
              transaction yet. Not spendable by another job.
  in transit  sent from cash, not yet credited on the venue (a Relay intent
              being filled, an Aster bridge deposit waiting for validators, a
              venue withdrawal on its way back). Counted in equity, not spendable.
  on venues   collateral inside each venue account (free + used margin + PnL).

  equity = cash + in_transit + sum(venue equity)
  spendable = cash - reserved

Every transfer is a row in `moves` with its rail tracking data (Relay request
id, tx hashes, the venue equity before the deposit) so the reconciler can
settle it even if the server restarted mid-transfer.

Concurrency: funding for a given user is serialized by a per-user lock. A
second trade that needs funding waits, then re-quotes against the balances
the first one left behind. Two trades can never spend the same dollar.
"""

import asyncio
import json
import logging
import time

import httpx

from .config import settings
from .db import db

log = logging.getLogger("cash")
_locks: dict[int, asyncio.Lock] = {}

# Treat a transfer as stuck after this long; the reconciler marks it failed so
# the user sees it, and keeps watching for a late credit.
STUCK_AFTER_S = {"relay": 600, "relay_solana": 900, "lighter_intent": 1800,
                 "aster_bridge": 1800, "hyperliquid_withdraw": 1800}


def funding_lock(user_id: int) -> asyncio.Lock:
    lock = _locks.get(user_id)
    if lock is None:
        lock = _locks[user_id] = asyncio.Lock()
    return lock


# ---- reservations ---------------------------------------------------------
def reserve(user_id: int, amount: float, job_id: str) -> int:
    return db.x("INSERT INTO reservations(user_id, amount, job_id, status, created_at) "
                "VALUES (?,?,?,?,?)", (user_id, amount, job_id, "active", time.time()))


def release(res_id: int | None, status: str = "released") -> None:
    if res_id:
        db.x("UPDATE reservations SET status=? WHERE id=? AND status='active'", (status, res_id))


def reserved(user_id: int) -> float:
    r = db.one("SELECT COALESCE(SUM(amount),0) AS s FROM reservations "
               "WHERE user_id=? AND status='active'", (user_id,))
    return r["s"]


def release_stale(max_age_s: float = 900) -> None:
    """Jobs die with the process; their reservations must not live forever."""
    db.x("UPDATE reservations SET status='expired' WHERE status='active' AND created_at < ?",
         (time.time() - max_age_s,))


# ---- moves ----------------------------------------------------------------
def open_move(user_id: int, src: str, dst: str, amount: float, fee: float, rail: str,
              job_id: str | None = None, **meta) -> int:
    return db.x("INSERT INTO moves(user_id, src, dst, amount, fee, rail, status, ref, meta, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (user_id, src, dst, amount, fee, rail, "pending", job_id,
                 json.dumps(meta), time.time()))


def update_move(move_id: int, status: str | None = None, **meta) -> None:
    row = db.one("SELECT meta FROM moves WHERE id=?", (move_id,))
    merged = {**json.loads(row["meta"] or "{}"), **meta}
    if status:
        db.x("UPDATE moves SET status=?, meta=?, done_at=? WHERE id=?",
             (status, json.dumps(merged), time.time() if status != "pending" else None, move_id))
    else:
        db.x("UPDATE moves SET meta=? WHERE id=?", (json.dumps(merged), move_id))


# ---- venue holds: margin earmarked for an order that has not been placed yet.
# Funding releases the per-user lock before the order goes out (onboarding can
# take a signature), so without this another trade could pull that collateral
# away to fund itself. In memory, like the jobs that own them.
_venue_holds: dict[tuple[int, str], dict[str, float]] = {}


def hold_venue(user_id: int, venue: str, job_id: str, amount: float) -> None:
    _venue_holds.setdefault((user_id, venue), {})[job_id] = amount


def release_venue(user_id: int, venue: str, job_id: str) -> None:
    _venue_holds.get((user_id, venue), {}).pop(job_id, None)


def venue_held(user_id: int, venue: str) -> float:
    return sum(_venue_holds.get((user_id, venue), {}).values())


def move_sent(move_id: int) -> bool:
    row = db.one("SELECT meta FROM moves WHERE id=?", (move_id,))
    return bool(row and json.loads(row["meta"] or "{}").get("sent"))


# ---- where a transfer's money is --------------------------------------------
# Most exits take two hops: the exchange pays out to the user's own wallet on
# its network, then that wallet sends the money through the bridge to cash. A
# move records which hop the money is on (meta["leg"], written by FundCtx):
#
#   out      left the source (the exchange is paying out, or a one-hop transfer
#            is on its way): in flight, counts as in transit
#   wallet   at rest in the user's own wallet between the hops. Nothing is
#            moving: the money is read live from that wallet (driver.parked)
#            and Move to cash sends it on. Never counted as in transit.
#   bridge   the wallet's transfer into the bridge is broadcast: in flight
#            again, and Relay knows how it ends
#
# A move therefore always ends: done (arrived), refunded (the bridge sent it
# back), cancelled (nothing ever left) or parked (stopped at rest in the wallet).
# Moves written before legs were recorded: leg 1 and leg 2 each left a marker.
_LEG1_MARKS = ("pacifica_withdraw", "arcus_withdrawal_id", "monad_withdraw_tx", "katana_withdrawal_id")
_LEG2_MARKS = ("exit_tx", "solana_exit_sig", "bsc_tx", "robinhood_exit_tx", "monad_exit_tx", "katana_exit_tx")


def leg(meta: dict) -> str | None:
    """out | wallet | bridge, or None when nothing has left yet."""
    if meta.get("leg"):
        return meta["leg"]
    if not meta.get("sent"):
        return None
    two_hop = any(k in meta for k in _LEG1_MARKS) or meta.get("route") == "bsc"
    if two_hop and meta.get("relay_request_id"):
        # the bridge quote was taken once the payout had landed; without a
        # broadcast transaction that quote was never used
        return "bridge" if any(meta.get(k) for k in _LEG2_MARKS) else "wallet"
    return "out"


def close_failed(move_id: int) -> str | None:
    """A transfer's job gave up. Settle the move by where its money is: never
    left -> cancelled; at rest in the user's wallet between hops -> parked.
    Money in flight stays pending: the reconciler follows it to the end.
    Returns the status written, if any."""
    row = db.one("SELECT status, meta FROM moves WHERE id=?", (move_id,))
    if not row or row["status"] not in ("pending", "stuck"):
        return None
    meta = json.loads(row["meta"] or "{}")
    status = "cancelled" if not meta.get("sent") else "parked" if leg(meta) == "wallet" else None
    if status:
        update_move(move_id, status)
    return status


def in_transit(user_id: int) -> float:
    """Value in flight: sent and not yet credited, at the amount expected to
    land. Money at rest in the user's wallet between hops is not in flight."""
    total = 0.0
    for m in db.q("SELECT * FROM moves WHERE user_id=? AND status IN ('pending','stuck') "
                  "AND src != 'external'", (user_id,)):
        meta = json.loads(m["meta"] or "{}")
        if meta.get("sent") and leg(meta) != "wallet":
            total += meta.get("receive", m["amount"] - m["fee"])
    return total


def pending_moves(user_id: int) -> list[dict]:
    out = []
    for m in db.q("SELECT * FROM moves WHERE user_id=? AND status IN ('pending','stuck') "
                  "ORDER BY id DESC", (user_id,)):
        m["meta"] = json.loads(m["meta"] or "{}")
        out.append(m)
    return out


# ---- relay tracking -------------------------------------------------------
async def relay_status(request_id: str) -> str:
    """waiting | pending | success | failure | refund (Relay /intents/status/v3)."""
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{settings.relay_api}/intents/status/v3", params={"requestId": request_id})
    return (r.json() or {}).get("status", "unknown")


# ---- reconciler ----------------------------------------------------------
PARKED_SHARE = 0.9          # this much of a transfer sitting in the wallet between hops = it stopped there
UNUSED_QUOTE_S = 900        # a bridge request still unseen by Relay this long after sending never got its money


class Reconciler:
    """Settles every transfer whose job is gone (it failed, or the server
    restarted), by where the money actually is. Each pending move ends:

      * nothing ever left                      -> cancelled
      * at rest in the user's wallet between   -> parked (read live from the
        two hops                                  wallet; Move to cash sends it on)
      * in the bridge: ask Relay               -> done | refunded
      * the exchange is still paying out       -> parked once the payout shows in
                                                  the wallet, done if it went
                                                  straight to cash
      * deposit by a venue-native rail         -> done once the venue shows it
      * none of these yet, past STUCK_AFTER_S  -> stuck: still watched, and the
                                                  only state that stays open
    """

    def __init__(self, accounts):
        self.acc = accounts
        self._task = None

    def start(self, active_jobs=lambda: set()):
        self._active = active_jobs
        self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        while True:
            try:
                release_stale()
                await self.sweep(self._active())
            except Exception as e:
                log.warning("reconcile pass failed: %s", e)
            await asyncio.sleep(30)

    async def sweep(self, active_jobs: set | None = None):
        rows = db.q("SELECT m.*, u.address FROM moves m JOIN users u ON u.id = m.user_id "
                    "WHERE m.status IN ('pending','stuck') AND m.created_at < ?",
                    (time.time() - 60,))
        for m in rows:
            if active_jobs and m["ref"] in active_jobs:
                continue                                  # its job is still driving it
            meta = json.loads(m["meta"] or "{}")
            user = db.one("SELECT * FROM users WHERE id=?", (m["user_id"],)) or \
                {"id": m["user_id"], "address": m["address"]}
            status = await self._settle(m, meta, user)
            if status:
                update_move(m["id"], status)
                log.info("move %s -> %s", m["id"], status)
            elif time.time() - m["created_at"] > STUCK_AFTER_S.get(m["rail"], 1800) \
                    and m["status"] != "stuck":
                update_move(m["id"], "stuck")

    async def _settle(self, m: dict, meta: dict, user: dict) -> str | None:
        """The move's final status if its money has come to rest, else None."""
        if not meta.get("sent"):
            return "cancelled"                            # the job is gone and nothing ever left
        where, to_cash = leg(meta), m["dst"] == "cash"
        if where == "wallet":
            return "parked"
        if meta.get("relay_request_id"):
            s = await relay_status(meta["relay_request_id"])
            status = {"success": "done", "refund": "refunded", "failure": "refunded"}.get(s)
            if not status and to_cash and s in ("waiting", "unknown") \
                    and time.time() - meta.get("sent_at", m["created_at"]) > UNUSED_QUOTE_S \
                    and await self._in_wallet(m, meta, user):
                return "parked"                           # the wallet's transfer never reached the bridge
            return status
        if to_cash:
            if "cash_before" in meta and \
                    await self.acc.cash(user) >= meta["cash_before"] + meta.get("receive", 0) * 0.97:
                return "done"
            if await self._in_wallet(m, meta, user):
                return "parked"                           # the payout landed after the job gave up
            return None
        if m["dst"] in self.acc.venues() and "equity_before" in meta:
            st = await self.acc.venue_state(user, m["dst"])
            if st.equity >= meta["equity_before"] + meta.get("receive", 0) * 0.97:
                return "done"
        return None

    async def _in_wallet(self, m: dict, meta: dict, user: dict) -> bool:
        """Is this exit's money sitting in the user's wallet on the exchange's network?"""
        if not settings.live or m["src"] not in self.acc.venues():
            return False
        try:
            have = await self.acc.driver(m["src"]).parked(user, max_age_s=0)
        except Exception:
            return False
        return have >= max(1.0, meta.get("receive", m["amount"] - m["fee"]) * PARKED_SHARE)
