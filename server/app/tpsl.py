"""Take-profit / stop-loss, as the exchange's own trigger orders.

Native only: the order sits on the exchange and fires on its mark price even
while our server is down (deploys, crashes). Per venue (docs checked 2026-12-09):

  hyperliquid  position TP/SL (grouping positionTpsl, size 0): follows the
               position's size; market trigger with 10% slippage tolerance
  lighter      STOP_LOSS / TAKE_PROFIT market orders, reduce-only, fixed size
               (re-placed when the position grows) and a 28-day expiry
               (refresh() re-places them before that)
  aster        STOP_MARKET / TAKE_PROFIT_MARKET with closePosition=true and
               workingType=MARK_PRICE: close whatever position is open
  pacifica     position TP/SL (POST /positions/tpsl): no amount = full
               position, market on trigger, trigger_price_type=mark_price
  arcus        position TP/SL (batchPlaceOrders grouping positionTpsl, quantity
               0, legs signed with op 4), mark price; one TP + one SL per market,
               legs expire (goodTilTime, 28 days: refresh() re-places them)
  risex        POST /v1/orders/tpsl, size_percent_bps 10000 (full position,
               resized with it), mark price, signed by the trading key; RISEx's
               OperatorHub executes it under a budget the wallet approves once
               (PermitSingle, 180 days); RISEx cancels them on a manual close
  perpl        trigger orders kept and fired by Perpl's servers: reduce-only
               Close orders with a mark-price condition, linked to the position
               (Perpl cancels them when it closes); fixed size, re-applied on add
  veranta      TP/SL fields on each on-chain trade (Avantis design), set with a
               signed UpdateTpSlReq that Veranta's operator executes gaslessly;
               a new trade slot (adding to a position) gets them re-applied

No venue promises to cancel a leftover TP/SL when the position closes some
other way, and a stale stop could close a NEW position on that market. So the
trade job clears leftovers before opening a fresh position, and the close job
clears them after closing.

One row per (user, venue, asset): the levels we set and the exchange's order
refs needed to cancel them.
"""
from __future__ import annotations

import json
import time

from .db import db

NATIVE = {"hyperliquid", "lighter", "aster", "pacifica", "veranta", "arcus", "risex", "perpl"}
# trigger orders that expire: refresh() re-places them before they do
EXPIRING = {"lighter", "arcus"}
# TP/SL tied to a fixed size or to individual trades: re-applied when the position grows
REAPPLY_ON_ADD = {"lighter", "veranta", "perpl"}
REFRESH_AFTER_S = 21 * 86400          # Lighter / Arcus trigger orders expire after 28 days

db.x("""CREATE TABLE IF NOT EXISTS tpsl (
    user_id INTEGER NOT NULL, venue TEXT NOT NULL, asset TEXT NOT NULL,
    side TEXT NOT NULL,                 -- long | short (the position's side)
    tp REAL, sl REAL,
    refs TEXT NOT NULL DEFAULT '{}',    -- exchange order ids, per venue
    placed_at REAL NOT NULL,
    PRIMARY KEY (user_id, venue, asset))""")


def supported(venue: str, live: bool) -> bool:
    """Paper mode simulates TP/SL on every venue (PaperBroker)."""
    return venue in NATIVE or not live


def get(user_id: int, venue: str, asset: str) -> dict | None:
    r = db.one("SELECT * FROM tpsl WHERE user_id=? AND venue=? AND asset=?", (user_id, venue, asset))
    return {**r, "refs": json.loads(r["refs"] or "{}")} if r else None


def for_user(user_id: int) -> dict[tuple[str, str], dict]:
    return {(r["venue"], r["asset"]): {**r, "refs": json.loads(r["refs"] or "{}")}
            for r in db.q("SELECT * FROM tpsl WHERE user_id=?", (user_id,))}


def save(user_id: int, venue: str, asset: str, side: str, tp: float | None, sl: float | None,
         refs: dict) -> None:
    db.x("INSERT INTO tpsl(user_id, venue, asset, side, tp, sl, refs, placed_at) VALUES (?,?,?,?,?,?,?,?) "
         "ON CONFLICT(user_id, venue, asset) DO UPDATE SET side=excluded.side, tp=excluded.tp, "
         "sl=excluded.sl, refs=excluded.refs, placed_at=excluded.placed_at",
         (user_id, venue, asset, side, tp, sl, json.dumps(refs), time.time()))


def drop(user_id: int, venue: str, asset: str) -> None:
    db.x("DELETE FROM tpsl WHERE user_id=? AND venue=? AND asset=?", (user_id, venue, asset))


def validate(side: str, mark: float, tp: float | None, sl: float | None,
             liq: float | None = None) -> str | None:
    """Plain-English problem with these levels, or None. `side` is the position's
    side (long/short); `mark` the current mark price."""
    long = side == "long"
    if tp is not None:
        if tp <= 0:
            return "Take profit must be a positive price"
        if (long and tp <= mark) or (not long and tp >= mark):
            return f"Take profit must be {'above' if long else 'below'} the current price"
    if sl is not None:
        if sl <= 0:
            return "Stop loss must be a positive price"
        if (long and sl >= mark) or (not long and sl <= mark):
            return f"Stop loss must be {'below' if long else 'above'} the current price"
        if liq and ((long and sl <= liq) or (not long and sl >= liq)):
            return "Stop loss is past your liquidation price, so it would never fire"
    return None


def as_view(row: dict | None) -> dict | None:
    """What the app shows on a position."""
    return {"tp": row["tp"], "sl": row["sl"]} if row and (row["tp"] or row["sl"]) else None
