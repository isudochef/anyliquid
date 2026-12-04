"""Rails: moving free cash (USDC on Arbitrum) into a venue account.

Quoting is identical in both modes and uses LIVE Relay quotes where a Relay
route exists, so paper-mode costs are real-world costs. Execution differs:
  paper -> debit the cash ledger, wait the rail's real ETA (x PAPER_TIME_SCALE),
           credit the venue ledger net of fees.
  live  -> build the Arbitrum transactions the user's embedded wallet sends
           (Relay steps, or a USDC transfer to Lighter's intent address); the
           job then polls the venue until the collateral is credited.
"""

import logging
import time
from dataclasses import asdict, dataclass

import httpx

from .config import (ARB_USDC, ARBITRUM_CHAIN_ID, HL_CHAIN_ID, HL_PERPS_USDC,
                     LIGHTER_CHAIN_ID, LIGHTER_PERPS_USDC, settings)
from .venues.registry import VENUES, rail_for

log = logging.getLogger(__name__)

SOLANA_CHAIN_ID = 792703809
SOLANA_USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
# Placeholders used only to price routes when the real recipient is not known
# yet (paper mode, or a quote before the venue account exists).
_DUMMY_EVM = "0x1111111111111111111111111111111111111111"
_DUMMY_LIGHTER_INDEX = "50000"
_DUMMY_SOL = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"
_QUOTE_TTL = 60
_cache: dict[tuple, tuple] = {}


@dataclass
class RailQuote:
    rail: str
    label: str
    eta_s: float
    send: float          # USDC leaving cash
    receive: float       # collateral credited on the venue
    fee: float           # send - receive: rail fee + activation + network fee
    activation_fee: float
    source: str          # "relay-live" | "model"
    network_fee: float = 0.0   # flat per-deposit fee (covers sponsored gas)

    @property
    def deposit(self) -> float:
        """USDC put into the venue's rail (send minus the network fee)."""
        return round(self.send - self.network_fee, 6)

    def to_dict(self):
        return {**asdict(self), "deposit": self.deposit}



def _relay_dest(venue: str, recipient: str | None) -> tuple[int, str, str]:
    if venue == "hyperliquid":
        return HL_CHAIN_ID, HL_PERPS_USDC, recipient or _DUMMY_EVM
    if venue == "lighter":
        return LIGHTER_CHAIN_ID, LIGHTER_PERPS_USDC, recipient or _DUMMY_LIGHTER_INDEX
    if venue == "pacifica":
        return SOLANA_CHAIN_ID, SOLANA_USDC, recipient or _DUMMY_SOL
    if venue == "perpl":                       # AUSD to the user's own Monad address
        from .venues.perpl_api import AUSD, CHAIN_ID
        return CHAIN_ID, AUSD, recipient or _DUMMY_EVM
    if venue == "katana":                      # vbUSDC to the user's Katana address
        from .venues.katana_api import CHAIN_ID, VBUSDC
        return CHAIN_ID, VBUSDC, recipient or _DUMMY_EVM
    if venue == "veranta":                     # USDC to the user's own Base wallet
        from .venues.veranta_api import CHAIN_ID, USDC
        return CHAIN_ID, USDC, recipient or _DUMMY_EVM
    if venue == "arcus":                       # USDG to the user's Robinhood Chain address
        from .venues.arcus_api import CHAIN_ID, USDG
        return CHAIN_ID, USDG, recipient or _DUMMY_EVM
    raise ValueError(f"no relay route to {venue}")


async def relay_quote(venue: str, amount: float, user: str | None = None,
                      recipient: str | None = None) -> dict:
    chain, currency, rcpt = _relay_dest(venue, recipient)
    body = {"user": user or _DUMMY_EVM, "recipient": rcpt,
            "originChainId": ARBITRUM_CHAIN_ID, "destinationChainId": chain,
            "originCurrency": ARB_USDC, "destinationCurrency": currency,
            "amount": str(int(round(amount * 1e6))), "tradeType": "EXACT_INPUT"}
    headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)
    d = r.json()
    if r.status_code != 200:
        raise RuntimeError(f"relay quote {venue}: {d.get('message', d)}")
    return d


async def relay_pull_quote(venue: str, amount: float, user: str,
                           lighter_index: int | None = None) -> dict:
    """Relay intent from a venue back to the user's own Arbitrum wallet.
    The recipient is always the user's address: there is no parameter for it."""
    if venue == "hyperliquid":
        origin = {"user": user, "originChainId": HL_CHAIN_ID, "originCurrency": HL_PERPS_USDC,
                  "amount": str(int(amount * 1e8))}       # HyperCore USDC: 8 decimals in Relay
    elif venue == "lighter":
        if lighter_index is None:
            raise ValueError("lighter exit needs the account index")
        origin = {"user": str(lighter_index), "originChainId": LIGHTER_CHAIN_ID,
                  "originCurrency": LIGHTER_PERPS_USDC, "amount": str(int(amount * 1e6))}
    else:
        raise ValueError(f"no relay route out of {venue}")
    body = {**origin, "recipient": user, "destinationChainId": ARBITRUM_CHAIN_ID,
            "destinationCurrency": ARB_USDC, "tradeType": "EXACT_INPUT"}
    headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)
    d = r.json()
    if r.status_code != 200:
        raise RuntimeError(f"relay quote {venue} -> cash: {d.get('message', d)}")
    return d


async def relay_authorize(post: dict, signature: str) -> None:
    """Relay 'signature' steps: POST the step's body with ?signature=."""
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.request(post.get("method", "POST"), settings.relay_api + post["endpoint"],
                            params={"signature": signature}, json=post.get("body"))
    if r.status_code != 200:
        raise RuntimeError(f"relay authorize: {r.text[:200]}")


async def pull_quote(venue: str, amount: float) -> dict:
    """Venue free collateral -> cash: what it costs and how long it takes.
    fee_in comes out of the amount sent; fee_on_top is debited on top of it
    (Lighter's $1 transfer fee); fee is the total the user pays."""
    v = VENUES[venue]
    fee, eta, source = v.withdraw_fee, v.withdraw_eta_s, "model"
    if venue == "lighter":
        fee = 0.02 + 0.001 * amount                       # Relay, from 2026-11-18 quotes
    bucket = max(5, round(amount, -1))
    key = ("pull", venue, bucket)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _QUOTE_TTL:
        fee, eta, source = *hit[1], "relay-live"
    elif venue == "hyperliquid":
        try:
            d = await relay_pull_quote(venue, bucket, _DUMMY_EVM)
            out = float(d["details"]["currencyOut"]["amountFormatted"])
            fee = max(0.0, bucket - out) * amount / bucket
            eta = float(d["details"].get("timeEstimate") or 2) + 6   # + Arbitrum confirmation
            _cache[key] = (time.time(), (fee, eta))
            source = "relay-live"
        except Exception:
            pass
    return {"venue": venue, "name": v.name, "fee_in": round(fee, 6), "fee_on_top": v.exit_fee_on_top,
            "fee": round(fee + v.exit_fee_on_top, 6), "eta_s": eta, "source": source}


_eta_hist: dict[str, tuple[float, float | None, int]] = {}


def observed_eta(rails_: tuple[str, ...]) -> tuple[float | None, int]:
    """Median seconds our own completed moves on these rails took (last 20,
    all users), and how many there were. Cached 5 minutes."""
    key = ",".join(rails_)
    hit = _eta_hist.get(key)
    if hit and time.time() - hit[0] < 300:
        return hit[1], hit[2]
    from .db import db
    rows = db.q(f"SELECT done_at - created_at AS d FROM moves WHERE status='done' AND done_at IS NOT NULL "
                f"AND rail IN ({','.join('?' * len(rails_))}) ORDER BY id DESC LIMIT 20", rails_)
    ds = sorted(r["d"] for r in rows if r["d"] and r["d"] > 0)
    med = ds[len(ds) // 2] if ds else None
    _eta_hist[key] = (time.time(), med, len(ds))
    return med, len(ds)


async def exit_estimate(venue: str, amount: float, parked: bool = False) -> dict:
    """What Move to cash costs and how long it takes, for the amount shown.
    Fee: the same quote the withdrawal uses. Time: our own history when we
    have at least 2 moves, else the venue's estimate."""
    if parked:                       # wallet one hop from the venue -> cash (jobs._withdraw_parked)
        fee, est, rails_ = 0.05, 15.0, (f"{venue}_wallet_exit",)
    else:
        pq = await pull_quote(venue, max(amount, 1.0))
        fee, est, rails_ = pq["fee"], pq["eta_s"], (f"{venue}_exit",)
    med, n = observed_eta(rails_)
    return {"fee": round(fee, 4), "eta_s": round(med if n >= 2 else est),
            "source": "history" if n >= 2 else "estimate", "samples": n}


async def _relay_cost(venue: str, amount: float) -> tuple[float, float] | None:
    """(fee_usd, eta_s) for an amount, from a cached live Relay quote."""
    bucket = round(amount, -1) or 10
    key = (venue, bucket)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _QUOTE_TTL:
        return hit[1]
    try:
        d = await relay_quote(venue, bucket)
        out = float(d["details"]["currencyOut"]["amountFormatted"])
        fee = max(0.0, bucket - out) + float((d["fees"].get("gas") or {}).get("amountUsd") or 0)
        res = (fee * amount / bucket, float(d["details"].get("timeEstimate") or 2) + 8)
    except Exception:
        return None
    _cache[key] = (time.time(), res)
    return res


async def quote(venue: str, need: float, account_exists: bool) -> RailQuote:
    """Cheapest transfer that leaves at least `need` USDC credited on `venue`."""
    rail = rail_for(venue, account_exists)
    v = VENUES[venue]
    activation = v.activation_fee if not account_exists else 0.0
    fee, eta, source = rail.fixed_fee + rail.pct_fee * need, rail.eta_s, "model"
    if rail.live_quote:
        live = await _relay_cost(venue, need)
        if live:
            fee, eta, source = live[0] + rail.fixed_fee, max(live[1], rail.eta_s), "relay-live"
    fee += need * v.collateral_haircut
    deposit = max(rail.min_usd, need + fee + activation)
    receive = deposit - fee - activation
    nf = await network_fee(venue)
    return RailQuote(rail.id, rail.label, eta, round(deposit + nf, 6), round(receive, 6),
                     round(fee + activation + nf, 6), activation, source, nf)


# Solana fees the app pays for a Pacifica deposit: one tx, two signatures
# (user + app fee payer), 5,000 lamports each, no priority fee.
SOLANA_DEPOSIT_LAMPORTS = 2 * 5_000
hub = None                                          # MarketHub, set by main at startup
_last_px: dict[str, float] = {}                     # last good price per asset


def _hub_mark(asset: str, max_age_s: float = 120) -> float | None:
    """Median mark across venues from the live market hub, if fresh."""
    if hub is None or time.time() - hub.updated_at > max_age_s:
        return None
    a = hub.assets.get(asset)
    marks = sorted(m.mark for m in (a.markets.values() if a else ()) if m.mark)
    return marks[len(marks) // 2] if marks else None


async def usd_price(asset: str) -> float | None:
    """Live price: market hub (all venues) -> Hyperliquid API -> last known.
    None if nothing is available; never a hard-coded guess."""
    px = _hub_mark(asset)
    if px is None:
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                px = float((await c.post("https://api.hyperliquid.xyz/info",
                                         json={"type": "allMids"})).json()[asset])
        except Exception:
            px = None
    if px:
        _last_px[asset] = px
    return px or _last_px.get(asset)


async def sol_usd() -> float | None:
    return await usd_price("SOL")


async def network_fee(venue: str) -> float:
    """What the user pays for gas on a deposit, same for every venue:
    gasless -> measured Arbitrum gas cost x margin, taken by the forwarder;
    else    -> flat NETWORK_FEE_USD, one USDC transfer (below).
    Plus the app-paid Solana fee on Pacifica deposits."""
    from . import gasless
    if gasless.enabled():
        try:
            fee = await gasless.fee_usd()
        except Exception as e:                      # never block a quote on it
            log.warning("gasless fee estimate failed (%s); using flat fee", e)
            fee = settings.network_fee_usd
    elif settings.live and not settings.fee_address:
        return 0.0
    else:
        fee = settings.network_fee_usd
    if venue == "pacifica" and (settings.solana_fee_payer_key or not settings.live):
        px = await sol_usd()
        if px:
            fee += SOLANA_DEPOSIT_LAMPORTS / 1e9 * px
        else:                                       # fee is ~$0.001: never block a deposit on it
            log.warning("no SOL price; Pacifica network fee charged without the Solana part")
    return round(fee, 6)


def with_network_fee(q: dict, txs: list[dict]) -> list[dict]:
    """Same for every venue: the deposit's transactions plus one USDC transfer
    of the flat network fee to the app. Sent last, so a rejected or failed
    deposit never charges it."""
    nf = float(q.get("network_fee") or 0)
    if nf <= 0 or not settings.fee_address:
        return txs
    return [*txs, {**erc20_transfer(ARB_USDC, settings.fee_address, nf), "label": "Network fee"}]


# ---- live execution helpers ---------------------------------------------
def erc20_transfer(token: str, to: str, amount: float) -> dict:
    data = ("0xa9059cbb" + to.lower().removeprefix("0x").rjust(64, "0")
            + hex(int(round(amount * 1e6)))[2:].rjust(64, "0"))
    return {"chainId": ARBITRUM_CHAIN_ID, "to": token, "data": data, "value": "0"}


def relay_transactions(quote_body: dict) -> list[dict]:
    txs = []
    for step in quote_body.get("steps", []):
        if step.get("kind") != "transaction":
            raise RuntimeError(f"unsupported relay step kind {step.get('kind')}")
        for item in step.get("items", []):
            d = item["data"]
            txs.append({"chainId": d["chainId"], "to": d["to"], "data": d["data"],
                        "value": d.get("value", "0"), "label": step.get("description")})
    return txs


async def arbitrum_usdc_balance(address: str) -> float:
    data = "0x70a08231" + address.lower().removeprefix("0x").rjust(64, "0")
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(settings.arbitrum_rpc, json={
            "jsonrpc": "2.0", "id": 1, "method": "eth_call",
            "params": [{"to": ARB_USDC, "data": data}, "latest"]})
    return int(r.json()["result"], 16) / 1e6
