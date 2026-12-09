"""Pause for deploys.

Railway stops the old server before the new one starts (the SQLite volume can't
be shared), so a deploy cuts off any job in flight, e.g. one waiting on a wallet
confirmation (2026-12-08: Veranta trade lost mid-onboarding). Before a deploy:
pause -> new trades/closes/withdrawals and gas refills are refused -> wait until
no job is running -> deploy. The pause lives in memory, so the new server starts
unpaused; it also lapses by itself after PAUSE_MAX_S in case a deploy never
happens.
"""
import time

PAUSE_MAX_S = 15 * 60
MESSAGE = "Anyliquid is updating. Try again in a minute."

_until = 0.0
refill_busy = False          # set by refill.tick while it moves the relayer's money


def pause() -> None:
    global _until
    _until = time.time() + PAUSE_MAX_S


def resume() -> None:
    global _until
    _until = 0.0


def paused() -> bool:
    return time.time() < _until


def remaining_s() -> int:
    return max(0, round(_until - time.time()))
