"""Closes made outside the app: TP/SL firing on the exchange, liquidations, or
the user closing on the exchange's own site.

History is replayed from our orders table (history.py), so a close the app
didn't place would leave the position "open" in history forever. sync()
compares each open lot in our ledger with the exchange's live position and,
when the exchange holds less, records the difference as closing fills:

  * the exchange's own fills where its driver can read them (fills_since:
    every live venue but Veranta, whose fills are only on-chain), matched by
    side, time and an order id we haven't recorded
  * otherwise an estimate at the level that most plausibly fired (TP, SL or
    liquidation, nearest to the current price), marked venue_ref='estimate'

Guards against recording a fake close:
  * a shortfall must be seen twice, CONFIRM_S apart (an exchange API that
    briefly returns no positions doesn't count)
  * users with a job running are skipped (their fill isn't recorded yet)
  * a venue whose state read failed is skipped
The closing order's job_id says what happened: outside:tp | outside:sl |
outside:liq | outside:venue (history shows it).
"""
from __future__ import annotations

import logging
import time

from . import history, tpsl
from .config import settings
from .db import db
from .venues.registry import VENUES

log = logging.getLogger("outside")

THROTTLE_S = 30
CONFIRM_S = 20
_last_run: dict[int, float] = {}
_suspect: dict[tuple, tuple[float, float]] = {}     # (user, venue, asset) -> (first seen, missing qty)


def _record(user_id: int, venue: str, asset: str, side: str, size: float, px: float, fee: float,
            ref: str, how: str, t: float, leverage) -> None:
    db.x("INSERT INTO orders(user_id, job_id, venue, asset, side, size, notional, avg_px, fee, "
         "builder_fee, reduce_only, status, venue_ref, error, created_at, leverage) "
         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
         (user_id, f"outside:{how}", venue, asset, side, size, size * px, px, fee, 0.0, 1,
          "filled", ref, None, t, leverage))


def _how(lot: dict, px: float, row: dict | None) -> str:
    """Which trigger a close at `px` most plausibly was."""
    long = lot["side"] == "long"
    if row:
        if row["tp"] and (px >= row["tp"] * 0.98 if long else px <= row["tp"] * 1.02):
            return "tp"
        if row["sl"] and (px <= row["sl"] * 1.02 if long else px >= row["sl"] * 0.98):
            return "sl"
    liq = _liq(lot)
    if liq and (px <= liq * 1.02 if long else px >= liq * 0.98):
        return "liq"
    return "venue"


def _liq(lot: dict) -> float | None:
    lev = lot.get("leverage")
    if not lev:
        return None
    return lot["entry"] * (1 - 0.9 / lev if lot["side"] == "long" else 1 + 0.9 / lev)


def _estimate_px(lot: dict, mark: float | None, row: dict | None) -> float:
    """No fills to read: the level nearest the current price (TP, SL or liq)."""
    levels = [x for x in ((row or {}).get("tp"), (row or {}).get("sl"), _liq(lot)) if x]
    if not mark:
        return levels[0] if levels else lot["entry"]
    return min(levels, key=lambda x: abs(x - mark)) if levels else mark


async def sync(acc, active_user_ids: set[int], user: dict, states: dict | None = None) -> int:
    """Record closes made outside the app for this user; returns fills recorded."""
    uid = user["id"]
    now = time.time()
    if not settings.live:
        return 0
    if uid in active_user_ids:          # its fill may not be recorded yet: start over afterwards
        for k in [k for k in _suspect if k[0] == uid]:
            _suspect.pop(k)
        return 0
    if now - _last_run.get(uid, 0) < THROTTLE_S:
        return 0
    _last_run[uid] = now
    orders = db.q("SELECT * FROM orders WHERE user_id=? ORDER BY created_at, id", (uid,))
    _, _, lots = history.build(orders)
    if not lots:
        return 0
    states = states or await acc.states(user)
    recorded = 0
    for lot in lots:
        venue, asset = lot["venue"], lot["asset"]
        st = states.get(venue)
        if not st or st.error or not st.exists:
            continue
        pos = next((p for p in st.positions if p.asset == asset), None)
        same_side = pos and (pos.size > 0) == (lot["side"] == "long")
        live = abs(pos.size) if same_side else 0.0
        vm = acc.hub.market(asset, venue)
        tol = max(lot["size"] * 0.005, getattr(vm, "qty_step", 0) or 0, 1e-9)
        missing = lot["size"] - live
        key = (uid, venue, asset)
        if missing <= tol:
            _suspect.pop(key, None)
            continue
        seen = _suspect.get(key)
        if not seen or abs(seen[1] - missing) > tol:
            _suspect[key] = (now, missing)          # first sighting: confirm next pass
            continue
        if now - seen[0] < CONFIRM_S:
            continue
        _suspect.pop(key, None)
        close_side = "sell" if lot["side"] == "long" else "buy"
        row = tpsl.get(uid, venue, asset)
        known = {o["venue_ref"] for o in orders if o["venue"] == venue and o.get("venue_ref")}
        fills = []
        trader = acc.driver(venue).trader(user)
        if hasattr(trader, "fills_since"):
            try:
                fills = sorted((f for f in await trader.fills_since(asset, lot["opened_at"] - 5)
                                if f["side"] == close_side and f["ref"] not in known
                                and f["t"] >= lot["opened_at"] - 1), key=lambda f: f["t"])
            except Exception as e:
                log.warning("fills %s %s user %s: %s", venue, asset, uid, e)
        left = missing
        for f in fills:
            if left <= tol:
                break
            size = min(f["size"], left)
            _record(uid, venue, asset, close_side, size, f["px"], f["fee"] * size / f["size"],
                    f["ref"], "liq" if f.get("liquidation") else _how(lot, f["px"], row),
                    f["t"], lot.get("leverage"))
            left -= size
            recorded += 1
        if left > tol:
            px = _estimate_px(lot, acc.hub.mark(asset, venue), row)
            fee = left * px * VENUES[venue].taker_bps / 1e4
            _record(uid, venue, asset, close_side, left, px, fee, "estimate",
                    _how(lot, px, row), now, lot.get("leverage"))
            recorded += 1
        if live <= tol:
            tpsl.drop(uid, venue, asset)
        log.info("recorded outside close %s %s user %s: %.6g (%d fills)", venue, asset, uid, missing, len(fills))
    return recorded
