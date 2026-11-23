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
    notes: tuple = field(default_factory=tuple)


_relay_hl = Rail("relay", "Relay → Hyperliquid perps", 10, 0.0, 0.0, 5, True)
_relay_lighter = Rail("relay", "Relay → Lighter account", 10, 0.0, 0.0001, 1, True)
_lighter_uda = Rail("lighter_intent", "Lighter deposit address (creates account)",
                    180, 0.0, 0.0, 5, False)
_relay_pacifica = Rail("relay_solana", "Relay → Solana, then Pacifica deposit",
                       20, 0.01, 0.0, 10, True)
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
        withdraw_fee=1.0, withdraw_eta_s=60, live=settings.pacifica_live,
        notes=("Closed beta: invite code needed; $500k equity cap",
               "Two hops: Relay to your Solana wallet, then Pacifica deposit (fee sponsored)")),
    "aster": Venue(
        "aster", "Aster", "Aster Chain", "USDT", 4.0, 0.0, 8.0,
        {"first": _aster_bridge, "repeat": _aster_bridge},
        # exit: Aster's own withdraw to Arbitrum, $0.51 (estimate-withdraw-fee, 2026-11-18)
        withdraw_fee=0.51, withdraw_eta_s=300, collateral_haircut=0.0001, live=settings.aster_live,
        notes=("No solver reaches Aster: deposits wait for 3/4 validators (1-5 min)",
               "USDC counted at 99.99% in multi-asset mode")),
}

# Routing tie-break when costs are equal: Hyperliquid has the widest list and
# one margin pool across HIP-3 DEXs (brief 3.4 step 1).
PREFERENCE = {"hyperliquid": 0, "lighter": 1, "pacifica": 2, "aster": 3}


def rail_for(venue: str, account_exists: bool) -> Rail:
    v = VENUES[venue]
    return v.rails["repeat" if account_exists else "first"]
