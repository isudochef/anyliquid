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

Most exits take two hops: the exchange pays out to the user's own wallet on
its network (the Midway), then that wallet sends the money through the bridge
to cash. FundCtx records which hop the money is on (sent / resting / bridging,
see cash.leg), so a transfer that stops between the hops is closed as parked,
with the money read live from that wallet, and is never left "in transit".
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
        """Money has left its source: the reservation becomes a real debit and
        the amount now counts as in-transit in the user's equity."""
        cash.release(self.reservation_id, "consumed")
        self.reservation_id = None
        cash.update_move(self.move_id, sent=True, sent_at=time.time(), leg="out", **meta)

    def resting(self, **meta) -> None:
        """Between the hops of an exit: the money is at rest in the user's own
        wallet on the exchange's network. It is read live from there
        (driver.parked), so from here it does not count as in transit; if the
        transfer stops now, the move closes as parked."""
        cash.update_move(self.move_id, leg="wallet", **meta)

    def bridging(self, relay_request_id: str | None, **meta) -> None:
        """The wallet's transfer into the bridge is broadcast: in flight again,
        and from here Relay knows how it ends. Only now is the Relay request
        tied to the move: a quote that was never paid into says nothing."""
        self.relay_id = relay_request_id
        if relay_request_id and self.group is not None:
            self.group["relay"][self.move_id] = self      # read live: receive can be revised
        if not cash.move_sent(self.move_id):
            meta["sent_at"] = time.time()
        cash.update_move(self.move_id, sent=True, leg="bridge", relay_request_id=relay_request_id, **meta)

    def note(self, **meta) -> None:
        if meta.get("relay_request_id"):
            self.relay_id = meta["relay_request_id"]
            if self.group is not None:
                self.group["relay"][self.move_id] = self      # read live: receive can be revised
        cash.update_move(self.move_id, **meta)


@dataclass(frozen=True)
class Midway:
    """Where an exchange's withdrawals come to rest before the bridge: a token
    in the user's own wallet on the exchange's network."""
    chain: object               # evm_chain.EvmChain
    token: str
    decimals: int
    symbol: str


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
    midway: Midway | None = None     # two-hop exits: the wallet the exchange pays out to
    deposit_uses_parked = False      # deposit() can fund a trade from money parked in that wallet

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
        """The user's money one hop from this venue: in their own wallet on its
        network, after a deposit or an exit stopped halfway. Read from the chain
        (cached briefly: the portfolio polls every few seconds)."""
        m = self.midway
        if not m:
            return 0.0
        cache = self.__dict__.setdefault("_parked", {})
        hit = cache.get(user["id"])
        if hit and time.time() - hit[0] < max_age_s:
            return hit[1]
        try:
            v = await m.chain.token_units(m.token, user["address"]) / 10 ** m.decimals
        except Exception:                 # RPC hiccup: the last value, but never a stale one
            return hit[1] if hit and time.time() - hit[0] < 60 else 0.0
        cache[user["id"]] = (time.time(), v)
        return v

    def forget_parked(self, user: dict) -> None:
        """The wallet balance just changed: read it fresh next time."""
        self.__dict__.get("_parked", {}).pop(user["id"], None)

    async def wallet_to_cash(self, job, user: dict, ctx: FundCtx, units: int, t0: float) -> str:
        """Second hop of an exit, the same for every Midway: `units` of the
        token in the user's wallet -> Relay -> their Arbitrum cash."""
        m, addr = self.midway, user["address"]
        amount = units / 10 ** m.decimals
        ctx.resting(wallet_chain=m.chain.name, wallet_amount=amount)
        try:
            await m.chain.ensure_gas(addr)
            q = await m.chain.relay_exit_quote(m.token, addr, units)
            res = await job.ask({"kind": "transactions",
                                 "label": f"Move {amount:,.2f} {m.symbol} from {m.chain.name} to your cash",
                                 "transactions": rails.relay_transactions(q)})
            ctx.bridging(q["requestId"], exit_tx=res.get("hashes"))
            self.forget_parked(user)
            t1 = time.time()
            while time.time() - t1 < 300:
                s = await cash.relay_status(q["requestId"])
                if s == "success":
                    break
                if s in ("refund", "failure"):
                    cash.update_move(ctx.move_id, "refunded")
                    raise DepositFailed(f"Relay refunded the transfer to your wallet on {m.chain.name}")
                await asyncio.sleep(1.5)
            else:
                raise DepositFailed("Relay has not filled the transfer yet; it will settle or refund")
            ctx.receive = float(q["details"]["currencyOut"]["amountFormatted"])
            ctx.note(receive=ctx.receive)
            await self.wait_cash(user, ctx, timeout_s=120)
            return f"${ctx.receive:,.2f} back in your cash ({time.time() - t0:.0f}s)"
        finally:
            self.forget_parked(user)

    async def withdraw_parked(self, job, user: dict, ctx: FundCtx) -> str:
        """Money left in the user's wallet on the exchange's network (a transfer
        that stopped halfway) -> their Arbitrum cash. No exchange account or
        exchange fee involved."""
        m = self.midway
        if not m:
            raise DepositFailed("nothing parked for this exchange")
        units = await m.chain.token_units(m.token, user["address"])
        if units < 10 ** m.decimals:
            raise DepositFailed(f"${units / 10 ** m.decimals:,.2f} {m.symbol} in your {m.chain.name} "
                                "wallet: too little to move")
        return await self.wallet_to_cash(job, user, ctx, units, time.time())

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
