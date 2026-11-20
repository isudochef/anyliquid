"""One interface over paper and live accounts: cash, venue state, drivers."""

import asyncio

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
