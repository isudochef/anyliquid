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
    # exits run side by side (Move all to cash) share one baseline and this
    # ledger, so one arrival is never counted for two exits
    group: dict | None = None
    relay_id: str | None = None

    def sent(self, **meta) -> None:
        """Money has left cash: the reservation becomes a real debit and the
        amount now counts as in-transit in the user's equity."""
        cash.release(self.reservation_id, "consumed")
        self.reservation_id = None
        cash.update_move(self.move_id, sent=True, sent_at=time.time(), **meta)

    def note(self, **meta) -> None:
        if meta.get("relay_request_id"):
            self.relay_id = meta["relay_request_id"]
            if self.group is not None:
                self.group["relay"][self.move_id] = self      # read live: receive can be revised
        cash.update_move(self.move_id, **meta)


def new_exit_group() -> dict:
    """Shared by exits running side by side from one cash baseline."""
    return {"plain": 0.0, "relay": {}}


async def _relay_status(rid: str) -> str:
    try:
        return await cash.relay_status(rid)
    except Exception:
        return "unknown"


async def _group_landed(ctx: FundCtx) -> float:
    """What sibling exits have already put into cash since the shared baseline."""
    sib = [c for mid, c in ctx.group["relay"].items() if mid != ctx.move_id]
    sts = await asyncio.gather(*[_relay_status(c.relay_id) for c in sib])
    return ctx.group["plain"] + sum(c.receive for c, st in zip(sib, sts) if st == "success")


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
        """Exit legs: done when the money is in the user's Arbitrum USDC.
        A Relay leg is confirmed by its own request status: exact, even while
        other exits land at the same time. Any other leg goes by the balance
        rising past the baseline; inside a group (Move all to cash) that rise
        first pays for siblings already confirmed, so one arrival never
        confirms two exits."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if ctx.relay_id:
                st = await _relay_status(ctx.relay_id)
                if st == "success":
                    return self._arrived(ctx)
                if st in ("refund", "failure"):
                    raise DepositFailed("the bridge refunded this transfer; the money is back "
                                        "in your wallet on the exchange's network")
            if not (ctx.relay_id and ctx.group):     # a lone exit may also go by balance
                bal = await rails.arbitrum_usdc_balance(user["address"])
                others = await _group_landed(ctx) if ctx.group else 0.0   # read after bal: errs strict
                if bal >= (ctx.cash_before or 0) + others + ctx.receive * 0.97:
                    return self._arrived(ctx)
            await asyncio.sleep(CREDIT_POLL_S)
        raise DepositFailed("sent but not in your cash yet; it will be picked up "
                            "automatically when it lands")

    @staticmethod
    def _arrived(ctx: FundCtx) -> None:
        cash.update_move(ctx.move_id, "done")
        if ctx.group is not None and not ctx.relay_id:
            ctx.group["plain"] += ctx.receive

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
