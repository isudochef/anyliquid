"""One interface over paper and live accounts: cash, venue state, drivers."""

import asyncio
import time

from . import cash
from .config import settings
from .db import db
from .rails import arbitrum_usdc_balance
from .venues import drivers as _drivers
from .venues.base import AccountState
from .venues.market_data import MarketHub
from .venues.paper import PaperBroker
from .venues.registry import VENUES


class Accounts:
    def __init__(self, hub: MarketHub):
        self.hub = hub
        self.paper = PaperBroker(hub)
        self.drivers = _drivers.build(hub)
        # Display quotes reuse a recent read of the user's balances (fetched
        # while they look at an asset); trades always read fresh.
        self._snap: dict[int, tuple[float, dict, float]] = {}
        self._inflight: dict[int, asyncio.Task] = {}

    SNAP_TTL_S = 20

    async def snapshot(self, user: dict, fresh: bool = False,
                       max_age: float | None = None) -> tuple[dict, float]:
        """(venue states, spendable cash), cached per user. A read already in
        flight is shared, so a quote arriving mid-warm-up waits for it."""
        uid = user["id"]
        hit = self._snap.get(uid)
        age = time.time() - hit[0] if hit else 1e9
        if not fresh and age < (self.SNAP_TTL_S if max_age is None else max_age):
            return hit[1], self._spendable(uid, hit[2])
        task = self._inflight.get(uid)
        if task is None or task.done():
            async def read():
                try:
                    states, bal = await asyncio.gather(self.states(user), self.cash(user))
                    self._snap[uid] = (time.time(), states, bal)
                    return states, bal
                finally:
                    self._inflight.pop(uid, None)
            task = self._inflight[uid] = asyncio.create_task(read())
        elif fresh:          # a trade must not reuse a read that began before it
            await asyncio.shield(task)
            return await self.snapshot(user, fresh=True)
        states, bal = await asyncio.shield(task)
        return states, self._spendable(uid, bal)

    @staticmethod
    def _spendable(uid: int, bal: float) -> float:
        return max(0.0, bal - cash.reserved(uid))     # holds change live; not cached

    def forget(self, user_id: int) -> None:
        self._snap.pop(user_id, None)

    def venues(self) -> list[str]:
        return list(self.hub.ex)

    def tradable(self, venue: str) -> bool:
        return not settings.live or VENUES[venue].live

    def driver(self, venue: str):
        return self.drivers[venue]

    async def cash(self, user: dict) -> float:
        """Hub balance: USDC in the user's Arbitrum wallet (live) or cash ledger."""
        if settings.live:
            try:
                return await arbitrum_usdc_balance(user["address"])
            except Exception:
                return 0.0
        return self.paper.balance(user["id"], "cash")

    async def spendable(self, user: dict) -> float:
        """Cash not already earmarked by another running job."""
        return max(0.0, await self.cash(user) - cash.reserved(user["id"]))

    async def venue_state(self, user: dict, venue: str) -> AccountState:
        try:
            if not settings.live:
                return await self.paper.account(user["id"], venue)
            if not VENUES[venue].live:
                return AccountState(venue, False, error="paper-only venue in this build")
            return await self.drivers[venue].state(user)
        except Exception as e:
            return AccountState(venue, False, error=f"{type(e).__name__}: {e}")

    async def states(self, user: dict) -> dict[str, AccountState]:
        vs = self.venues()
        res = await asyncio.gather(*[self.venue_state(user, v) for v in vs])
        return dict(zip(vs, res))

    def onboarded(self, user: dict, venue: str) -> bool:
        return db.venue_account(user["id"], venue)["status"] == "ready"
