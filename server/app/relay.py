"""The one door to Relay's quote endpoint.

Relay throttles quote requests (HTTP 429, errorCode RATE_LIMITED), and since
2026-12-11 it throttles requests without an API key hard. A throttled quote
was turned away before Relay did anything, so asking again is always safe.

Two kinds of caller:
  patient (default)  a transfer that is under way. Money may already be between
                     two hops, so we wait and ask again rather than fail it.
  not patient        a fee estimate for the screen. It has a fallback, so it
                     gives up at once, and stays away for a minute after any
                     throttle so the allowance is left for real transfers.
"""

import asyncio
import logging
import time

import httpx

from .config import settings

log = logging.getLogger("relay")

RETRY_WAITS_S = (2, 4, 8, 15, 20)     # then give up: ~50 s in all
ESTIMATE_COOLDOWN_S = 60
BUSY = "The bridge is busy right now. Nothing was sent; try again in a minute."

_limited_at = 0.0


def _throttled(status: int, d: dict) -> bool:
    return status == 429 or d.get("errorCode") == "RATE_LIMITED"


async def quote(body: dict, patient: bool = True) -> tuple[int, dict]:
    """POST the quote. Returns (HTTP status, JSON body); callers keep their own
    wording for other failures. A throttle that outlasts the waits comes back
    as 429 with a plain message."""
    global _limited_at
    if not patient and time.time() - _limited_at < ESTIMATE_COOLDOWN_S:
        return 429, {"message": BUSY, "errorCode": "RATE_LIMITED"}
    headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
    waits = RETRY_WAITS_S if patient else ()
    for attempt in range(len(waits) + 1):
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)
        try:
            d = r.json()
        except ValueError:
            d = {"message": r.text[:200]}
        if not isinstance(d, dict):
            d = {"message": str(d)[:200]}
        if not _throttled(r.status_code, d):
            return r.status_code, d
        _limited_at = time.time()
        if attempt == len(waits):
            break
        wait = waits[attempt]
        try:                                   # Relay documents no Retry-After; honour one if sent
            wait = min(30.0, max(wait, float(r.headers.get("retry-after") or 0)))
        except ValueError:
            pass
        log.warning("relay quote throttled%s, asking again in %ss (try %d of %d)",
                    "" if settings.relay_api_key else " (no API key set)", wait, attempt + 1, len(waits))
        await asyncio.sleep(wait)
    return 429, {"message": BUSY, "errorCode": "RATE_LIMITED"}
