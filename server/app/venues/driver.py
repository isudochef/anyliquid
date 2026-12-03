"""Live venue drivers: one class per venue, same interface.

The job runner only ever talks to this interface:

    state(user)                        -> AccountState (equity, free, positions)
    onboard(job, user)                 one-time: user's wallet delegates a trade-only key
    deposit(job, user, quote, ctx)     move cash -> venue, return once credited
    trader(user).place(...)            place an order with the delegated key
    withdraw(job, user, amount, ctx)   venue -> cash (where built)

A deposit is the only multi-party step: the job asks the browser to sign /
send something, records what was sent on the move row (so the reconciler can
finish it after a restart), then waits until the venue shows the credit.
"""

import asyncio
import time
from dataclasses import dataclass

from .. import cash, gasless, rails
from ..db import db
from .base import AccountState

CREDIT_POLL_S = 3


class DepositFailed(Exception):
    pass


@dataclass
class FundCtx:
    """One transfer in flight: its move row, cash reservation and baseline."""
    move_id: int
    reservation_id: int | None
    receive: float              # expected credit on the venue (or in cash, for exits)
    equity_before: float
    cash_before: float | None = None    # exits: Arbitrum USDC before, to confirm arrival

    def sent(self, **meta) -> None:
        """Money has left cash: the reservation becomes a real debit and the
        amount now counts as in-transit in the user's equity."""
        cash.release(self.reservation_id, "consumed")
        self.reservation_id = None
        cash.update_move(self.move_id, sent=True, sent_at=time.time(), **meta)

    def note(self, **meta) -> None:
        cash.update_move(self.move_id, **meta)


class VenueDriver:
    id = ""
    onboard_before_funding = False   # Aster: agent approval works pre-deposit; needed to read balance

    def __init__(self, hub):
        self.hub = hub
        self._traders: dict[int, object] = {}

    def va(self, user: dict) -> dict:
        return db.venue_account(user["id"], self.id)

    def onboarded(self, user: dict) -> bool:
        return self.va(user)["status"] == "ready"

    async def state(self, user: dict) -> AccountState:
        raise NotImplementedError

    async def onboard(self, job, user: dict) -> None:
        raise NotImplementedError

    async def deposit(self, job, user: dict, q: dict, ctx: FundCtx) -> None:
        raise NotImplementedError

    def trader(self, user: dict):
        t = self._traders.get(user["id"])
        if t is None:
            t = self._traders[user["id"]] = self._make_trader(user)
        return t

    def _make_trader(self, user: dict):
        raise NotImplementedError

    async def parked(self, user: dict, max_age_s: float = 30) -> float:
        """USDC already one hop from this venue (e.g. in the user's Solana
        wallet after a Pacifica deposit stopped halfway). deposit() uses it
        before moving new cash, so the router counts it as funding."""
        return 0.0

    async def withdraw(self, job, user: dict, amount: float, ctx: FundCtx) -> str:
        raise DepositFailed(f"withdrawing from {self.id} in-app is not built yet; "
                            "use the venue's own app")

    # ---- shared helpers ----------------------------------------------------
    async def wait_credit(self, user: dict, ctx: FundCtx, timeout_s: float) -> None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            await asyncio.sleep(CREDIT_POLL_S)
            st = await self.state(user)
            if st.exists and st.equity >= ctx.equity_before + ctx.receive * 0.97:
                return
        raise DepositFailed("deposit sent but not credited yet; it will be picked up "
                            "automatically when it lands")

    async def wait_cash(self, user: dict, ctx: FundCtx, timeout_s: float) -> None:
        """Exit legs: done when the user's Arbitrum USDC shows the money."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            bal = await rails.arbitrum_usdc_balance(user["address"])
            if bal >= (ctx.cash_before or 0) + ctx.receive * 0.97:
                cash.update_move(ctx.move_id, "done")
                return
            await asyncio.sleep(CREDIT_POLL_S)
        raise DepositFailed("sent but not in your cash yet; it will be picked up "
                            "automatically when it lands")

    async def send_usdc(self, job, user: dict, q: dict, txs: list[dict], label: str,
                        ctx: FundCtx) -> None:
        """Every deposit's money leaves the wallet here, same for every venue.
        Gasless: one signature, our relayer pays the ETH and the forwarder
        takes q["network_fee"] in USDC. Otherwise the wallet sends the txs
        itself (plus the flat fee transfer) and pays its own gas."""
        if gasless.enabled():
            try:
                h, fee = await gasless.deposit(job, user["address"], txs, float(q.get("network_fee") or 0),
                                               label, on_hash=lambda h: ctx.note(gasless_tx=h))
            except gasless.GaslessError as e:
                raise DepositFailed(str(e))
            ctx.sent(tx_hashes=[h], gasless=True, network_fee=fee)
            return
        res = await job.ask({"kind": "transactions", "label": label,
                             "transactions": rails.with_network_fee(q, txs)})
        ctx.sent(tx_hashes=res.get("hashes"))

    async def relay_deposit(self, job, user: dict, q: dict, ctx: FundCtx, recipient: str,
                            timeout_s: float = 300) -> dict:
        """Relay intent from the user's Arbitrum wallet. Returns the Relay
        quote body once Relay reports the fill (the venue credit is awaited by
        the caller, since Pacifica needs a second hop first)."""
        body = await rails.relay_quote(self.id, q["deposit"], user["address"], recipient)
        txs = rails.relay_transactions(body)
        ctx.note(relay_request_id=body["requestId"], recipient=recipient)
        await self.send_usdc(job, user, q, txs, f"Move ${q['deposit']:,.2f} via Relay", ctx)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            await asyncio.sleep(2)
            s = await cash.relay_status(body["requestId"])
            if s == "success":
                return body
            if s in ("refund", "failure"):
                cash.update_move(ctx.move_id, "refunded")
                raise DepositFailed("Relay could not fill the transfer and refunded it to "
                                    "your wallet")
        raise DepositFailed("Relay has not filled the transfer yet; it will settle or refund")
