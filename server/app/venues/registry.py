"""Static facts per venue.

Fees and funding intervals are copied from the funding-rate-arbitrage scanner
(scanner/venues.py), where each was verified against venue docs/APIs. Rail
numbers come from plan/Perp aggregator build brief.md sections 4, 6 and 7, plus
live Relay quotes measured 2026-11-15:
  Arbitrum USDC -> Hyperliquid perps : $0 relayer fee ($20 and $300)
  Arbitrum USDC -> Lighter (existing): ~0.01%  ($0.02 on $20, $0.10 on $1000)
  Arbitrum USDC -> Lighter (no acct) : ~$3.6 flat -> use Lighter's own intent
                                        address for the first deposit instead
"""

from dataclasses import dataclass, field

from ..config import settings


@dataclass(frozen=True)
class Rail:
    """How cash on Arbitrum reaches the venue's trading account."""
    id: str
    label: str            # shown to the user as the "preparing" description
    eta_s: float          # typical time from tx sent to collateral credited
    fixed_fee: float      # $ per transfer (excl. quoted % fees)
    pct_fee: float        # fraction of amount, used when no live quote
    min_usd: float
    live_quote: bool      # fee/time fetched from Relay at quote time


@dataclass(frozen=True)
class Venue:
    id: str
    name: str
    chain: str
    settle: str                      # settlement stablecoin
    taker_bps: float
    maker_bps: float
    funding_interval_h: float        # fallback when ccxt does not report one
    rails: dict                      # 'first' / 'repeat' -> Rail
    withdraw_fee: float              # venue -> hub (Arbitrum) exit cost
    withdraw_eta_s: float
    activation_fee: float = 0.0      # one-time, first ever deposit
    live: bool = False               # real orders implemented in this MVP
    collateral_haircut: float = 0.0  # USDC deposited into a USDT venue
    pullable: bool = False           # free collateral can come back to cash in seconds,
                                     # so the router may spend it on other venues
    exit_fee_on_top: float = 0.0     # venue fee debited on top of the amount sent out
    users: str = ""                  # live mode: only these user ids ("1,7"); "" or "*" = everyone
    notes: tuple = field(default_factory=tuple)


_relay_hl = Rail("relay", "Relay → Hyperliquid perps", 10, 0.0, 0.0, 5, True)
_relay_lighter = Rail("relay", "Relay → Lighter account", 10, 0.0, 0.0001, 1, True)
_lighter_uda = Rail("lighter_intent", "Lighter deposit address (creates account)",
                    180, 0.0, 0.0, 5, False)
_relay_pacifica = Rail("relay_solana", "Relay → Solana, then Pacifica deposit",
                       20, 0.01, 0.0, 10.25, True)      # Pacifica refuses deposits under $10
# Relay Arbitrum USDC -> Monad AUSD to the user's wallet (~1 s, $0.03 on $20, quoted
# 2026-11-27), then the wallet deposits into Perpl's Exchange (msg.sender only).
# Perpl refuses deposits under 10 AUSD.
_relay_perpl = Rail("relay_monad", "Relay → Monad, then Perpl deposit", 12, 0.0, 0.0, 10.25, True)
# Relay Arbitrum USDC -> USDG on Robinhood Chain with destination calls that deposit
# into Arcus for the user (~1 s; $10.07 in -> $10.00 credited, quoted 2026-11-30).
# The destination calls cost ~$0.05 more than a plain transfer: fixed_fee.
_relay_arcus = Rail("relay_robinhood", "Relay → Arcus account", 10, 0.05, 0.0, 5, True)
# One USDC transfer on Arbitrum to the user's RISEx deposit address; RISEx's
# LayerZero bridge credits the exchange account in ~3-5 min. $20 minimum.
# Relay Arbitrum USDC -> USDC in the user's own Base wallet (~2 s, cents). Veranta
# pulls collateral from that wallet per trade, so this is the whole deposit.
_relay_veranta = Rail("relay_base", "Relay → your Base wallet", 10, 0.0, 0.0, 5, True)
# Relay Arbitrum USDC -> vbUSDC on Katana with destination calls that deposit into
# Katana Perps for the user (~1 s; $10.07 in -> $10.00 credited, quoted 2026-12-04).
_relay_katana = Rail("relay_katana", "Relay → Katana Perps account", 10, 0.07, 0.0, 5, True)
_risex_deposit = Rail("risex_address", "RISEx deposit address (LayerZero)", 240, 0.0, 0.0, 20, False)
# measured 2026-11-18: $10.35503 sent, $10.35503 credited (no bridge fee)
_aster_bridge = Rail("aster_bridge", "Aster deposit contract on Arbitrum",
                     180, 0.0, 0.0, 5, False)

VENUES: dict[str, Venue] = {
    "hyperliquid": Venue(
        "hyperliquid", "Hyperliquid", "HyperCore", "USDC", 4.5, 1.5, 1.0,
        {"first": _relay_hl, "repeat": _relay_hl},
        # exit via Relay (HyperCore -> Arbitrum): ~$0.005 and ~1 s measured 2026-11-18,
        # vs $1 / ~5 min for Hyperliquid's own withdraw3
        withdraw_fee=0.01, withdraw_eta_s=10, activation_fee=1.0, live=True, pullable=True,
        notes=("HIP-3 markets (trade.xyz stocks, etc.) share the account",)),
    "lighter": Venue(
        "lighter", "Lighter", "Lighter zk-rollup", "USDC", 0.0, 0.0, 8.0,
        {"first": _lighter_uda, "repeat": _relay_lighter},
        # exit: Lighter transfer -> Relay -> Arbitrum. Lighter charges $1 per transfer
        # on top (transferFeeInfo); Relay ~$0.02 + 0.1% (quoted 2026-11-18)
        withdraw_fee=0.04, withdraw_eta_s=10, exit_fee_on_top=1.0, live=True, pullable=True,
        notes=("Zero fees on standard accounts",
               "First deposit creates the account (minutes); later ones are seconds")),
    "pacifica": Venue(
        "pacifica", "Pacifica", "Solana", "USDC", 4.0, 1.5, 1.0,
        {"first": _relay_pacifica, "repeat": _relay_pacifica},
        # exit: agent-signed withdraw to the Solana wallet ($1) -> Relay -> Arbitrum (~$0.03)
        withdraw_fee=1.03, withdraw_eta_s=60, live=settings.pacifica_live, users=settings.pacifica_users,
        notes=("Closed beta: invite code needed; $500k equity cap",
               "Two hops: Relay to your Solana wallet, then Pacifica deposit (fee sponsored)")),
    "aster": Venue(
        "aster", "Aster", "Aster Chain", "USDT", 4.0, 0.0, 8.0,
        {"first": _aster_bridge, "repeat": _aster_bridge},
        # exit: Aster's own withdraw to Arbitrum, $0.51 (estimate-withdraw-fee, 2026-11-18)
        withdraw_fee=0.51, withdraw_eta_s=300, collateral_haircut=0.0001, live=settings.aster_live,
        notes=("No solver reaches Aster: deposits wait for 3/4 validators (1-5 min)",
               "USDC counted at 99.99% in multi-asset mode")),
    "perpl": Venue(
        "perpl", "Perpl", "Monad", "AUSD", 3.45, 0.45, 2580 / 3600,
        {"first": _relay_perpl, "repeat": _relay_perpl},
        # exit: wallet withdrawCollateral on Monad -> Relay deposit address -> Arbitrum
        withdraw_fee=0.05, withdraw_eta_s=20, live=settings.perpl_live, users=settings.perpl_users,
        notes=("Isolated margin: each position has its own collateral",
               "Settles in AUSD; Relay swaps your USDC on the way in and out",
               "Not available in the US or UK")),
    "arcus": Venue(
        "arcus", "Arcus", "Robinhood Chain", "USDG", 4.5, 1.5, 1.0,
        {"first": _relay_arcus, "repeat": _relay_arcus},
        # exit: wallet-signed withdraw to Robinhood Chain (seconds, free) -> Relay
        # deposit address -> Arbitrum (~$0.04 on $20, 2026-11-30)
        withdraw_fee=0.05, withdraw_eta_s=20, live=settings.arcus_live, users=settings.arcus_users,
        notes=("Stocks, ETFs, commodities and crypto, 24/7; by dYdX Labs on Robinhood Chain",
               "Perps are invite-only: one invite code per wallet, asked once",
               "Settles in USDG; Relay swaps your USDC on the way in and out",
               "Not available in the US, UK or Canada")),
    "risex": Venue(
        "risex", "RISEx", "RISE Chain", "USDC", 3.0, 1.0, 1.0,
        {"first": _risex_deposit, "repeat": _risex_deposit},
        # exit: wallet-signed permit; RISEx bridges to Arbitrum (LayerZero), $1 fee
        withdraw_fee=1.0, withdraw_eta_s=240, live=settings.risex_live, users=settings.risex_users,
        notes=("Fully on-chain order book on RISE Chain: crypto, US stocks and commodities",
               "Invite-only for now: one invite code per wallet, asked once",
               "Deposits start at $20 and take ~3-5 min; withdrawals cost $1",
               "Not available in the US")),
    "veranta": Venue(
        "veranta", "Veranta", "Base", "USDC", 4.5, 1.0, 1.0,
        {"first": _relay_veranta, "repeat": _relay_veranta},
        # exit: USDC from the Base wallet -> Relay deposit address -> Arbitrum
        withdraw_fee=0.03, withdraw_eta_s=30, live=settings.veranta_live, users=settings.veranta_users,
        notes=("Formerly Avantis: crypto, forex, metals and stocks on Base, priced by oracle",
               "No order book: fills at the oracle price plus a small spread; fees 0.045% to open "
               "and to close on crypto",
               "Minimum position $100 ($300 on forex); collateral stays in your Base wallet "
               "between trades",
               "Not available in the US")),
    "katana": Venue(
        "katana", "Katana Perps", "Katana", "USDC", 1.9, 0.475, 8.0,
        {"first": _relay_katana, "repeat": _relay_katana},
        # exit: withdraw to the Katana wallet ($0.05) -> Relay deposit address -> Arbitrum
        withdraw_fee=0.08, withdraw_eta_s=40,
        live=settings.katana_live and bool(settings.katana_api_key), users=settings.katana_users,
        notes=("By the IDEX team on the Katana chain: order book matching, on-chain settlement",
               "Lowest fees here: 0.019% taker; 10 crypto markets",
               "Market orders are capped at 0.3% from the index price",
               "Not available in the US")),
}

# Routing tie-break when costs are equal: Hyperliquid has the widest list and
# one margin pool across HIP-3 DEXs (brief 3.4 step 1).
PREFERENCE = {"hyperliquid": 0, "lighter": 1, "pacifica": 2, "aster": 3, "perpl": 4, "arcus": 5, "risex": 6, "veranta": 7, "katana": 8}


def open_to(venue: str, user: dict) -> bool:
    """Live venues being tested with a few accounts first (Venue.users)."""
    ids = VENUES[venue].users
    return not ids or ids == "*" or str(user["id"]) in {x.strip() for x in ids.split(",")}


def rail_for(venue: str, account_exists: bool) -> Rail:
    v = VENUES[venue]
    return v.rails["repeat" if account_exists else "first"]
