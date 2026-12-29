"""Routing engine (brief section 3.4).

For "long/short X with $margin at Nx" every venue listing X gets a route:
  1. Executable price from walking the venue's live book at the order size.
  2. Margin required vs free collateral already on that venue.
  3. If short, the rail that tops it up from cash: fee + ETA (live Relay quote).
  4. Score = trading fees + slippage + rail fee + funding over a horizon
             + a dollar penalty per second of waiting
     with strong preference for a venue already holding a position in X (so a
     user never ends up with the same asset split across venues by accident).
The best feasible route wins; the user can override with any other.
"""

import asyncio
import math
from dataclasses import asdict, dataclass, field

from . import cash as cash_mod
from . import minimums, tpsl
from . import rails
from .accounts import Accounts
from .config import settings
from .venues.market_data import walk_book
from .venues.paper import builder_fee_rate
from .venues.registry import PREFERENCE, VENUES, open_to

ONBOARD_ETA_S = {"hyperliquid": 3, "lighter": 15, "pacifica": 3, "aster": 3, "perpl": 3,
                 "arcus": 20,
                 "risex": 20,
                 "veranta": 25,
                 "katana": 15}                       # + an invite code the first time


@dataclass
class Route:
    venue: str
    venue_name: str
    symbol: str | None
    feasible: bool
    reason: str | None = None
    price: float | None = None           # expected average fill
    slippage_bps: float = 0.0
    notional: float = 0.0
    qty: float = 0.0
    fee: float = 0.0                     # venue taker fee
    builder_fee: float = 0.0             # app revenue
    funding_h: float | None = None
    funding_cost: float = 0.0            # over ROUTER_FUNDING_HOURS, + = you pay
    free_on_venue: float = 0.0
    margin_needed: float = 0.0
    shortfall: float = 0.0
    rail: dict | None = None
    sources: list = field(default_factory=list)   # pulls from other venues into cash first
    needs_onboarding: bool = False
    eta_s: float = 0.0
    total_cost: float = 0.0              # fees you pay: trading + builder + transfer
    slippage_cost: float = 0.0           # vs this venue's own mid
    price_diff: float = 0.0              # vs the best fill price among feasible venues
    score: float = 0.0
    tags: list = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


async def _route(acc: Accounts, user: dict, asset: str, venue: str, side: str,
                 margin: float, leverage: float, state, cash: float,
                 pullable: dict[str, float] | None = None, fresh: bool = True,
                 need_tpsl: bool = False) -> Route:
    v = VENUES[venue]
    vm = acc.hub.market(asset, venue)
    r = Route(venue, v.name, vm.symbol if vm else None, False)
    if not vm or not vm.mark:
        r.reason = "not listed"
        return r
    if not acc.tradable(venue):
        r.reason = "paper-only in this build"
        return r
    if settings.live and not open_to(venue, user):
        r.reason = f"{v.name} is being tested with a few accounts first"
        return r
    if need_tpsl and not tpsl.supported(venue, settings.live):
        r.reason = f"take profit / stop loss isn't available on {v.name} yet"
        return r
    if venue in PRICE_CHECKED and _off_price(acc, asset, venue, vm.mark):
        r.reason = "price doesn't match other exchanges (different instrument?)"
        return r
    if settings.live and vm.hip3 and not settings.hip3_live:
        r.reason = "Hyperliquid stock markets turned off (HL_HIP3_LIVE)"
        return r
    if settings.live and venue == "pacifica" and not user.get("solana_address"):
        r.reason = "needs your Solana wallet linked"
        return r
    if leverage > vm.max_leverage:
        r.reason = f"max leverage {vm.max_leverage:g}x"
        return r
    notional = margin * leverage
    r.notional, r.funding_h = notional, vm.funding_h
    if vm.min_notional and notional < vm.min_notional:
        r.reason = f"minimum order ${vm.min_notional:g}"
        return r
    if settings.live and settings.max_trade_usd > 0 and notional > settings.max_trade_usd:
        r.reason = f"live-mode cap ${settings.max_trade_usd:g} notional"
        return r
    try:
        book = await acc.hub.book(venue, vm.symbol, max_age=None if fresh else PREVIEW_BOOK_AGE_S)
    except Exception as e:
        r.reason = f"order book unavailable ({type(e).__name__})"
        return r
    bids, asks = book["bids"], book["asks"]
    if not bids or not asks:
        r.reason = "empty order book"
        return r
    mid = (bids[0][0] + asks[0][0]) / 2
    qty = notional / mid
    if vm.min_qty and qty < vm.min_qty * 0.999:
        r.reason = f"minimum order {vm.min_qty:g} {asset} (≈${vm.min_qty * mid:,.0f})"
        return r
    # published minimum, or one learned from an earlier "too small" rejection
    floor_usd = max(vm.min_notional or 0.0, minimums.get(venue, asset))
    if floor_usd:
        # drivers round the size DOWN to the lot step, which can drop a $10.00 order
        # under a $10 minimum (Pacifica AAVE: 0.1061 -> 0.10 = $9.43, rejected)
        step = vm.qty_step or 0.0
        sent = math.floor(qty / step + 1e-9) * step if step else qty
        if sent * mid < floor_usd * 1.002:
            need = ((math.floor(floor_usd * 1.002 / mid / step) + 1) * step * mid) if step else floor_usd * 1.002
            r.reason = f"minimum order ${floor_usd:,.2f} (try ≈${need:,.2f} or more)"
            return r
    avg, filled = walk_book(asks if side == "buy" else bids, qty)
    if not avg or filled < qty * 0.999:
        r.reason = "book too thin for this size"
        return r
    r.price, r.qty = avg, qty
    r.slippage_bps = abs(avg / mid - 1) * 1e4
    if r.slippage_bps > settings.max_slippage * 1e4:
        r.reason = f"slippage {r.slippage_bps:.0f} bps"
        return r
    slip_cost = abs(avg - mid) * qty
    r.fee = notional * v.taker_bps / 1e4
    r.builder_fee = notional * builder_fee_rate(venue)
    direction = 1 if side == "buy" else -1
    r.funding_cost = (vm.funding_h or 0) * notional * settings.funding_horizon_h * direction

    free = max(0.0, state.free - cash_mod.venue_held(user["id"], venue))   # minus in-flight orders
    r.free_on_venue = free
    r.margin_needed = notional / leverage * (1 + settings.margin_buffer) + r.fee + r.builder_fee
    r.shortfall = max(0.0, r.margin_needed - free)
    va_exists = state.exists or acc.onboarded(user, venue)
    rail_fee = 0.0
    drv = acc.driver(venue) if settings.live else None
    parked = await drv.parked(user) if drv and drv.deposit_uses_parked and r.shortfall > 0 else 0.0
    if r.shortfall > 0 and parked >= max(rails.rail_for(venue, va_exists).min_usd - 0.3, r.shortfall):
        # the venue's deposit takes it from where it's parked: no cash moves
        r.rail = {"rail": "parked", "label": f"Your wallet → {v.name}", "eta_s": 15, "send": 0.0,
                  "receive": parked, "fee": 0.0, "activation_fee": 0.0, "source": "wallet",
                  "network_fee": 0.0, "deposit": 0.0}
        r.eta_s += 15
        r.tags.append("uses-parked")
    elif r.shortfall > 0:
        q = await rails.quote(venue, r.shortfall, va_exists)
        r.rail = q.to_dict()
        rail_fee = q.fee
        r.eta_s += q.eta_s
        if q.send > cash + 1e-9:
            others = {v: a for v, a in (pullable or {}).items() if v != venue and a > 0}
            r.sources, missing = await plan_pulls(q.send - cash, others)
            if missing > 1e-9:
                where = " + ".join([f"${cash:,.2f} cash"] + [f"${a:,.2f} on {VENUES[v].name}"
                                                            for v, a in others.items()])
                r.reason = f"needs ${q.send:,.2f}, you have {where}" if others \
                    else f"needs ${q.send:,.2f} cash, you have ${cash:,.2f}"
                r.tags.append("insufficient-cash")
            else:
                rail_fee += sum(s["fee"] for s in r.sources)
                r.eta_s += max(s["eta_s"] for s in r.sources)
                r.tags.append("uses-venue-balance")
    r.needs_onboarding = not acc.onboarded(user, venue)
    if r.needs_onboarding:
        r.eta_s += ONBOARD_ETA_S.get(venue, 5)
        drv = acc.driver(venue)                # no access yet and no code of ours to unlock it
        if settings.live and getattr(drv, "access", {}).get(user["id"]) is False \
                and not getattr(drv, "house_invite", ""):
            r.tags.append("invite-code")     # shown, but only picked when chosen or the only one
    r.eta_s += 1   # order round trip
    r.total_cost = r.fee + r.builder_fee + rail_fee
    r.slippage_cost = slip_cost
    # price is added across venues in quote(): the fill price itself is compared,
    # not each venue's slippage from its own mid
    # Ranking = exactly what the user is shown: fees + fill price (added in
    # quote()). Funding is informational. Waiting is free by default
    # (ROUTER_WAIT_COST_PER_S); on near-ties the faster, then preferred, venue wins.
    r.score = r.total_cost + settings.wait_cost_per_s * r.eta_s \
        + r.eta_s * 1e-6 + PREFERENCE.get(venue, 9) * 1e-7
    if any(p.asset == asset for p in state.positions):
        r.score -= 1e6
        r.tags.append("existing-position")
    if r.shortfall == 0:
        r.tags.append("instant")
    r.feasible = r.reason is None
    return r


PREVIEW_BOOK_AGE_S = 6      # order books a preview quote may reuse


async def warm(acc: Accounts, user: dict, asset: str) -> None:
    """Pre-fetch what a quote for `asset` needs (balances, order books, bridge
    fees for a typical first deposit) so the trade screen prices instantly."""
    a = acc.hub.asset(asset)
    if not a:
        return
    async def book(v):
        vm = acc.hub.market(asset, v)
        if vm and vm.mark and acc.tradable(v):
            await acc.hub.book(v, vm.symbol, max_age=PREVIEW_BOOK_AGE_S)
    states, _ = await acc.snapshot(user, max_age=8)
    empty = [v for v in a.markets if v in states and states[v].free < 10 and acc.tradable(v)]
    await asyncio.gather(*[book(v) for v in a.markets],
                         *[rails.quote(v, 10, states[v].exists or acc.onboarded(user, v)) for v in empty],
                         return_exceptions=True)


# Venues whose tickers are matched to other venues' assets by name only: a
# market priced far from the rest is a different instrument (or a broken feed).
PRICE_CHECKED = {"arcus", "risex", "veranta"}
PRICE_TOLERANCE = 0.2


def _off_price(acc: Accounts, asset: str, venue: str, mark: float) -> bool:
    a = acc.hub.asset(asset)
    others = sorted(m.mark for v, m in (a.markets.items() if a else ()) if v != venue and m.mark)
    if not others:
        return False
    ref = others[len(others) // 2]
    return abs(mark / ref - 1) > PRICE_TOLERANCE


PULL_MARGIN = 0.01      # leave cents on the source venue; round pulls up a little
MIN_PULL = 1.0          # smallest exit worth sending when cash is only a little short


async def plan_pulls(extra: float, pullable: dict[str, float]) -> tuple[list[dict], float]:
    """Cover `extra` dollars of missing cash from venues' free collateral,
    cheapest exit first. Returns (pulls, still_missing)."""
    pulls = []
    quotes = [await rails.pull_quote(v, extra) for v in pullable]
    for pq in sorted(quotes, key=lambda x: x["fee"]):
        if extra <= 1e-9:
            break
        avail = pullable[pq["venue"]] - pq["fee_on_top"]      # e.g. Lighter's $1 comes on top
        want = extra + pq["fee_in"] + PULL_MARGIN
        # a few cents short still needs a real exit: move at least MIN_PULL (the
        # rest just lands in cash) rather than declaring the trade unaffordable
        send = round(min(avail, max(want, MIN_PULL)), 2)
        if send - pq["fee_in"] <= 0.05:
            continue
        if pq["fee"] > 0.25 and pq["fee"] > (send - pq["fee_in"]) * 0.5:
            continue                         # the exit would cost more than half of what it brings
        want = max(want, send)
        fee_in = pq["fee_in"] * send / max(want, 1e-9)
        receive = send - fee_in
        pulls.append({**pq, "send": send, "fee_in": round(fee_in, 6),
                      "fee": round(fee_in + pq["fee_on_top"], 6), "receive": round(receive, 6)})
        extra -= receive
    return pulls, max(0.0, extra)


async def quote(acc: Accounts, user: dict, asset: str, side: str, margin: float,
                leverage: float, fresh: bool = True, need_tpsl: bool = False) -> dict:
    """fresh=False (the trade screen's live preview) reuses balances read in the
    last few seconds and slightly older order books; trades always pass fresh."""
    a = acc.hub.asset(asset)
    if not a:
        raise ValueError(f"unknown asset {asset}")
    if margin <= 0 or leverage < 1:
        raise ValueError("margin must be > 0 and leverage >= 1")
    states, cash = await acc.snapshot(user, fresh=fresh)
    pullable = {v: max(0.0, round(st.free - PULL_MARGIN - cash_mod.venue_held(user["id"], v), 2))
                for v, st in states.items() if VENUES[v].pullable and st.exists and acc.tradable(v)}
    routes = await asyncio.gather(*[
        _route(acc, user, asset, v, side, margin, leverage, states[v], cash, pullable, fresh, need_tpsl)
        for v in a.markets if v in states])
    ok = [r for r in routes if r.feasible and r.price]
    if ok:
        best_px = min(r.price for r in ok) if side == "buy" else max(r.price for r in ok)
        for r in ok:
            r.price_diff = (r.price - best_px) * r.qty if side == "buy" else (best_px - r.price) * r.qty
            r.score += r.price_diff
            if r.price_diff < 1e-9:
                r.tags.append("best-price")
    routes = sorted(routes, key=lambda r: (not r.feasible, "invite-code" in r.tags, r.score))
    best = routes[0] if routes and routes[0].feasible else None
    if best:
        best.tags.append("best")
    return {"asset": asset, "side": side, "margin": margin, "leverage": leverage,
            "cash": cash, "best": best.venue if best else None,
            "routes": [r.to_dict() for r in routes]}
