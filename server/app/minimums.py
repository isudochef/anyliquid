"""Order minimums learned from exchange rejections.

Most exchanges publish their minimum order size and market_data reads it, but
some don't (Pacifica's $10 wasn't in its market data; Perpl reports 0). When an
order comes back "too small", we remember the smallest dollar size that market
will take, the router skips that venue below it, and the trade job retries
on the next cheapest exchange.
"""
from __future__ import annotations

import logging
import re
import time

from .db import db

log = logging.getLogger(__name__)

db.x("""CREATE TABLE IF NOT EXISTS learned_minimums (
    venue TEXT NOT NULL, asset TEXT NOT NULL, min_usd REAL NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY (venue, asset))""")

TOO_SMALL = re.compile(
    r"too (low|small)|under the minimum|below (the )?min|"
    r"min(imum)?[ _-]?(order|notional|size|amount|value)|invalid_amount", re.I)
# "... 9.4280 < 10" -> 10 (the exchange stating its own limit)
_STATED = re.compile(r"(\d+(?:\.\d+)?)\s*<\s*(\d+(?:\.\d+)?)")

_cache: dict[tuple[str, str], float] = {
    (r["venue"], r["asset"]): r["min_usd"]
    for r in db.q("SELECT venue, asset, min_usd FROM learned_minimums")}


def is_too_small(error: str | None) -> bool:
    return bool(error and TOO_SMALL.search(error))


def get(venue: str, asset: str) -> float:
    """Smallest order value ($) this market is known to accept; 0 if unknown."""
    return _cache.get((venue, asset), 0.0)


def learn(venue: str, asset: str, error: str, tried_usd: float) -> float:
    """Record a "too small" rejection. Uses the limit the exchange stated when
    it gives one, else marks just above the size that failed."""
    m = _STATED.search(error or "")
    stated = float(m.group(2)) if m else 0.0
    # a stated limit in dollars sits near the order value; anything else (coins,
    # raw integer units) is ignored in favour of the size that failed
    floor = stated if 0.5 * tried_usd <= stated <= 20 * max(tried_usd, 1) else tried_usd * 1.05
    new = max(get(venue, asset), floor)
    _cache[(venue, asset)] = new
    db.x("INSERT INTO learned_minimums(venue, asset, min_usd, updated_at) VALUES (?,?,?,?) "
         "ON CONFLICT(venue, asset) DO UPDATE SET min_usd=excluded.min_usd, updated_at=excluded.updated_at",
         (venue, asset, new, time.time()))
    log.warning("learned minimum %s %s: $%.2f (from: %s)", venue, asset, new, (error or "")[:120])
    return new
