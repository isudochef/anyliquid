"""Paper broker: simulated venue accounts that fill against REAL order books.

Port of the scanner's PaperExecutor (scanner/execution.py) made multi-user and
DB-backed: fills walk the venue's live book at order time, charge the venue's
base-tier taker fee plus our builder fee, and realize PnL on reductions.

Each venue ledger is siloed, exactly like the real thing: collateral sitting
on Lighter cannot margin a Hyperliquid position. Money only moves between
ledgers through rails (see rails.py), which charge the real-world fee and
take the real-world time.
"""

import time

from ..config import settings
from ..db import db
from .base import AccountState, Fill, Position
from .market_data import MarketHub, walk_book
from .registry import VENUES


def builder_fee_rate(venue: str) -> float:
    if venue == "hyperliquid" and settings.hl_builder_address:
        return settings.hl_builder_fee_tenths_bp / 1e5
    if venue == "lighter" and settings.lighter_integrator_account:
        return settings.lighter_integrator_fee_bps / 1e4
    if venue == "perpl" and settings.perpl_builder_id:
        return settings.perpl_builder_fee_per_100k / 1e5
    return 0.0


class PaperBroker:
    def __init__(self, hub: MarketHub):
        self.hub = hub

    # ---- balances -------------------------------------------------------
    def balance(self, user_id: int, ledger: str) -> float:
        row = db.one("SELECT collateral FROM paper_balances WHERE user_id=? AND venue=?",
                     (user_id, ledger))
        return row["collateral"] if row else 0.0

    def credit(self, user_id: int, ledger: str, amount: float) -> None:
        db.x("INSERT INTO paper_balances(user_id, venue, collateral) VALUES (?,?,?) "
             "ON CONFLICT(user_id, venue) DO UPDATE SET collateral = collateral + excluded.collateral",
             (user_id, ledger, amount))

    def debit(self, user_id: int, ledger: str, amount: float) -> None:
        with db.tx():
            bal = self.balance(user_id, ledger)
            if bal + 1e-9 < amount:
                raise ValueError(f"insufficient {ledger} balance: {bal:.2f} < {amount:.2f}")
            db.conn.execute("UPDATE paper_balances SET collateral = collateral - ? "
                            "WHERE user_id=? AND venue=?", (amount, user_id, ledger))

    # ---- account --------------------------------------------------------
    def _positions(self, user_id: int, venue: str) -> list[Position]:
        out = []
        for r in db.q("SELECT * FROM paper_positions WHERE user_id=? AND venue=? AND size != 0",
                      (user_id, venue)):
            vm = self.hub.market(r["asset"], venue)
            lev = r["leverage"] or 1
            liq = r["entry"] * (1 - 0.9 / lev if r["size"] > 0 else 1 + 0.9 / lev)
            out.append(Position(venue, r["asset"], vm.symbol if vm else r["asset"], r["size"],
                                r["entry"], vm.mark if vm else None, r["leverage"], liq,
                                margin_mode="cross", funding=0.0))
        return out

    async def _fire_tpsl(self, user_id: int, venue: str) -> None:
        """Paper stand-in for the exchange's trigger orders: close at market once
        the mark crosses a level, record the fill, drop the levels."""
        from .. import tpsl                      # app.tpsl imports db only
        for p in self._positions(user_id, venue):
            row = tpsl.get(user_id, venue, p.asset)
            if not row or not p.mark:
                continue
            long = p.size > 0
            hit = "tp" if row["tp"] and (p.mark >= row["tp"] if long else p.mark <= row["tp"]) else \
                  "sl" if row["sl"] and (p.mark <= row["sl"] if long else p.mark >= row["sl"]) else None
            if not hit:
                continue
            side = "sell" if long else "buy"
            fill = await self.place(user_id, venue, p.asset, side, qty=abs(p.size),
                                    leverage=p.leverage or 1, reduce_only=True)
            if fill.ok:
                db.x("INSERT INTO orders(user_id, job_id, venue, asset, side, size, notional, avg_px, fee, "
                     "builder_fee, reduce_only, status, venue_ref, error, created_at, leverage) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (user_id, f"tpsl:{hit}", venue, p.asset, side, fill.size, fill.size * fill.avg_px,
                      fill.avg_px, fill.fee, fill.builder_fee, 1, "filled", hit, None, time.time(),
                      p.leverage))
                tpsl.drop(user_id, venue, p.asset)

    async def account(self, user_id: int, venue: str) -> AccountState:
        await self._fire_tpsl(user_id, venue)
        exists = bool(db.one("SELECT 1 FROM paper_balances WHERE user_id=? AND venue=?",
                             (user_id, venue)))
        collateral = self.balance(user_id, venue)
        pos = self._positions(user_id, venue)
        equity = collateral + sum(p.upnl for p in pos)
        used = sum(p.notional / (p.leverage or 1) for p in pos)
        for p in pos:   # rough isolated-style liq price for display
            if p.leverage:
                p.liq_price = p.entry * (1 - (1 / p.leverage) * 0.9 * (1 if p.size > 0 else -1))
        return AccountState(venue, exists, equity, max(0.0, equity - used), pos)

    # ---- trading --------------------------------------------------------
    async def place(self, user_id: int, venue: str, asset: str, side: str,
                    notional: float | None = None, qty: float | None = None,
                    leverage: float = 1, reduce_only: bool = False) -> Fill:
        vm = self.hub.market(asset, venue)
        if not vm:
            return Fill(False, error=f"{asset} not listed on {venue}")
        book = await self.hub.book(venue, vm.symbol)
        bids, asks = book["bids"], book["asks"]
        if not bids or not asks:
            return Fill(False, error="empty order book")
        mid = (bids[0][0] + asks[0][0]) / 2
        cur = db.one("SELECT * FROM paper_positions WHERE user_id=? AND venue=? AND asset=?",
                     (user_id, venue, asset))
        held = cur["size"] if cur else 0.0
        signed_dir = 1 if side == "buy" else -1
        if qty is None:
            qty = (notional or 0) / mid
        if reduce_only:
            if held * signed_dir >= 0:
                return Fill(False, error="reduce-only order would increase position")
            qty = min(qty, abs(held))
        if qty <= 0:
            return Fill(False, error="zero size")
        avg, filled = walk_book(asks if side == "buy" else bids, qty)
        if not avg or filled <= 0:
            return Fill(False, error="no fillable liquidity")
        if avg > mid * (1 + settings.max_slippage) or avg < mid * (1 - settings.max_slippage):
            return Fill(False, error=f"slippage beyond {settings.max_slippage:.1%}; book too thin")
        filled_usd = filled * avg
        fee = filled_usd * VENUES[venue].taker_bps / 1e4
        bfee = filled_usd * builder_fee_rate(venue)

        new_size = held + signed_dir * filled
        realized = 0.0
        if held * signed_dir >= 0:          # opening / adding
            entry = ((abs(held) * cur["entry"] if cur else 0) + filled * avg) / abs(new_size)
            lev = leverage
        else:                               # reducing / flipping
            closed = min(abs(held), filled)
            realized = closed * (avg - cur["entry"]) * (1 if held > 0 else -1)
            entry = avg if new_size * held < 0 else (cur["entry"] if new_size else 0)
            lev = leverage if new_size * held < 0 else cur["leverage"]

        # margin check for exposure-increasing fills
        if abs(new_size) > abs(held):
            acct = await self.account(user_id, venue)
            extra_margin = (abs(new_size) - abs(held)) * avg / lev
            if acct.free < extra_margin + fee + bfee - 1e-9:
                return Fill(False, error=f"insufficient margin on {venue}: free "
                            f"{acct.free:.2f} < {extra_margin + fee + bfee:.2f}")

        with db.tx():
            db.conn.execute(
                "INSERT INTO paper_positions(user_id, venue, asset, size, entry, leverage) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(user_id, venue, asset) DO UPDATE SET "
                "size=excluded.size, entry=excluded.entry, leverage=excluded.leverage",
                (user_id, venue, asset, new_size if abs(new_size) > 1e-12 else 0.0, entry, lev))
            db.conn.execute(
                "INSERT INTO paper_balances(user_id, venue, collateral) VALUES (?,?,?) "
                "ON CONFLICT(user_id, venue) DO UPDATE SET collateral = collateral + excluded.collateral",
                (user_id, venue, realized - fee - bfee))
        return Fill(True, filled, avg, fee, bfee, ref="paper",
                    raw={"mid": mid, "realized_pnl": realized,
                         "slip_bps": abs(avg / mid - 1) * 1e4})
