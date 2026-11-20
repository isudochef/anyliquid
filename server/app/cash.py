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


def in_transit(user_id: int) -> float:
    """Value sent but not yet credited, at the amount expected to land."""
    total = 0.0
    for m in db.q("SELECT * FROM moves WHERE user_id=? AND status IN ('pending','stuck') "
                  "AND src != 'external'", (user_id,)):
        meta = json.loads(m["meta"] or "{}")
        if meta.get("sent"):        # only counts once it has left cash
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
class Reconciler:
    """Settles transfers whose job is gone (server restart) or that stalled.

    For each pending/stuck move that has left cash:
      * Relay rails: ask Relay. success -> done; refund/failure -> 'refunded'
        (the money is back in the user's wallet; Relay refunds on origin).
      * Venue-native rails (Aster bridge, Lighter intent): the venue equity
        recorded before the deposit vs now.
      * Past STUCK_AFTER_S with no answer -> 'stuck', surfaced to the user.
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
            meta = json.loads(m["meta"] or "{}")
            if not meta.get("sent") or (active_jobs and m["ref"] in active_jobs):
                continue
            user = {"id": m["user_id"], "address": m["address"]}
            status = None
            if meta.get("relay_request_id"):
                s = await relay_status(meta["relay_request_id"])
                status = {"success": "done", "refund": "refunded", "failure": "refunded"}.get(s)
            elif m["dst"] == "cash" and "cash_before" in meta:      # venue withdrawal
                if await self.acc.cash(user) >= meta["cash_before"] + meta.get("receive", 0) * 0.97:
                    status = "done"
            elif m["dst"] in self.acc.venues() and "equity_before" in meta:
                st = await self.acc.venue_state(user, m["dst"])
                if st.equity >= meta["equity_before"] + meta.get("receive", 0) * 0.97:
                    status = "done"
            if status:
                update_move(m["id"], status)
                log.info("move %s -> %s", m["id"], status)
            elif time.time() - m["created_at"] > STUCK_AFTER_S.get(m["rail"], 1800) \
                    and m["status"] != "stuck":
                update_move(m["id"], "stuck")
