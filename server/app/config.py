"""Runtime configuration, read once from the environment (and server/.env)."""

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv() -> None:
    env = Path(__file__).resolve().parent.parent / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].split("\t#", 1)[0]   # drop inline comments
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _b(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class Settings:
    # "paper": real market data + real fee quotes, simulated venue accounts and
    # rails. "live": real orders and real deposits (mainnet). See README.
    mode: str = os.environ.get("APP_MODE", "paper").lower()
    db_path: str = os.environ.get(
        "DB_PATH", str(Path(__file__).resolve().parent.parent / "aggregator.db"))
    # Signs session tokens AND derives the key that encrypts agent keys at rest.
    # Must be stable across restarts or stored agent keys become unreadable.
    server_secret: str = os.environ.get("SERVER_SECRET", "dev-only-change-me")
    privy_app_id: str = os.environ.get("PRIVY_APP_ID", "")
    # Optional: lets the server read the user's verified email and wallets from
    # Privy's REST API at login (Dashboard -> App settings -> App secret).
    privy_app_secret: str = os.environ.get("PRIVY_APP_SECRET", "")
    # Signing secret of the Privy webhook endpoint (whsec_...), for /api/webhooks/privy
    privy_webhook_secret: str = os.environ.get("PRIVY_WEBHOOK_SECRET", "").strip()
    cors_origins: tuple = tuple(
        os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(","))
    # Domains. The marketing page is served at / on SITE_HOSTS and the app at /
    # on APP_HOST (main.HostRouting). Any other host (localhost, the Railway
    # domain) keeps the app at / and the marketing page at /landing/.
    app_host: str = os.environ.get("APP_HOST", "app.anyliquid.xyz").strip().lower()
    site_hosts: tuple = tuple(h.strip().lower() for h in os.environ.get(
        "SITE_HOSTS", "www.anyliquid.xyz,anyliquid.xyz").split(",") if h.strip())

    # Revenue. Hyperliquid builder fee in tenths of a bp (50 = 5 bp = 0.05%,
    # Fomo/Infinex level); empty builder address disables it.
    hl_builder_address: str = os.environ.get("HL_BUILDER_ADDRESS", "").lower()
    hl_builder_fee_tenths_bp: int = int(os.environ.get("HL_BUILDER_FEE_TENTHS_BP", 50))
    # Lighter integrator (needs Plus/Premium tier to charge >0).
    lighter_integrator_account: int = int(os.environ.get("LIGHTER_INTEGRATOR_ACCOUNT", 0))
    lighter_integrator_fee_bps: float = _f("LIGHTER_INTEGRATOR_FEE_BPS", 0)
    lighter_api_key_index: int = int(os.environ.get("LIGHTER_API_KEY_INDEX", 4))

    # CoinGecko API (app/coingecko.py): market-wide funding, spot and Solana onchain
    # prices. Works without a key at a few calls a minute, minus the onchain data.
    coingecko_api_key: str = os.environ.get("COINGECKO_API_KEY", "")
    coingecko_plan: str = os.environ.get("COINGECKO_PLAN", "demo").lower()   # demo | pro (paid and hackathon keys)

    # Routing.
    funding_horizon_h: float = _f("ROUTER_FUNDING_HOURS", 8)   # funding shown over this horizon
    wait_cost_per_s: float = _f("ROUTER_WAIT_COST_PER_S", 0.0)  # $ penalty per second of ETA (0 = rank on cost only)
    margin_buffer: float = _f("ROUTER_MARGIN_BUFFER", 0.03)       # top up 3% over required margin
    max_slippage: float = _f("MAX_SLIPPAGE", 0.01)

    # Live-mode safety rails.
    max_trade_usd: float = _f("MAX_TRADE_USD", 100)   # notional cap per order in live mode; 0 = no cap
    # Gasless deposits (app/gasless.py): the wallet signs a USDC authorization,
    # our relayer pays the ETH through the GaslessDeposit contract, and the
    # user pays the exact gas cost in USDC (trued up deposit to deposit). Needs both set.
    gasless_forwarder: str = os.environ.get("GASLESS_FORWARDER", "").strip()
    relayer_key: str = os.environ.get("RELAYER_KEY", "").strip()      # hot key, holds ETH only
    # Without gasless: flat network fee per deposit, one USDC transfer to
    # FEE_ADDRESS added to the deposit's transactions (the wallet pays gas).
    # Live mode charges it only when FEE_ADDRESS is set; paper always simulates it.
    network_fee_usd: float = _f("NETWORK_FEE_USD", 0.02)
    fee_address: str = os.environ.get("FEE_ADDRESS", "").strip()
    # HIP-3 live orders (xyz:NVDA, ...): the account is switched to unified mode on first use.
    hip3_live: bool = _b("HL_HIP3_LIVE", True)
    # Pacifica is closed beta: keep live trading off until a beta-enabled wallet is tested.
    pacifica_live: bool = _b("PACIFICA_LIVE", False)
    pacifica_users: str = os.environ.get("PACIFICA_USERS", "").strip()     # ids or "*" (Venue.users)
    # Aster refuses orders from US server IPs ("Service not available in your region").
    aster_live: bool = _b("ASTER_LIVE", True)
    # Aster exits via BNB Chain + Relay ($0.11 + Relay vs $0.51 direct). Comma-separated
    # user ids while it's being tested; "*" for everyone.
    aster_bsc_users: str = os.environ.get("ASTER_BSC_USERS", "").strip()
    bsc_rpc: str = os.environ.get("BSC_RPC", "https://bsc-dataseed.bnbchain.org")
    # Perpl (Monad, AUSD collateral). Live trading per user id while it's tested
    # ("*" = everyone); paper mode lists it for everyone regardless.
    perpl_live: bool = _b("PERPL_LIVE", True)
    perpl_users: str = os.environ.get("PERPL_USERS", "").strip()
    perpl_api: str = os.environ.get("PERPL_API", "https://app.perpl.xyz/api")
    # Builder code (assigned by Perpl, 1-255) and the fee charged per order in
    # hundred-thousandths (10 = 1 bp). 0 = no builder fee.
    perpl_builder_id: int = int(os.environ.get("PERPL_BUILDER_ID", 0))
    perpl_builder_fee_per_100k: int = int(os.environ.get("PERPL_BUILDER_FEE_PER_100K", 0))
    monad_rpc: str = os.environ.get("MONAD_RPC", "https://rpc.monad.xyz")
    # Arcus (Robinhood Chain, USDG). Perps are invite-only per wallet; live
    # trading per user id while it's tested (Venue.users).
    arcus_live: bool = _b("ARCUS_LIVE", True)
    arcus_users: str = os.environ.get("ARCUS_USERS", "").strip()
    arcus_api: str = os.environ.get("ARCUS_API", "https://api.arcus.xyz")
    robinhood_rpc: str = os.environ.get("ROBINHOOD_RPC", "https://rpc.mainnet.chain.robinhood.com")
    # RISEx (RISE Chain, USDC). Gated mainnet: one invite code per wallet. Live
    # trading only for these user ids until it's tested ("*" = everyone).
    risex_live: bool = _b("RISEX_LIVE", True)
    risex_users: str = os.environ.get("RISEX_USERS", "1").strip()
    # Our referral code (rise.trade/invite/<code>). RISEx confirmed it unlocks any
    # number of wallets, so nobody has to find a code. Empty = ask the user for one.
    risex_invite_code: str = os.environ.get("RISEX_INVITE_CODE", "vtx6j3nx").strip()
    risex_api: str = os.environ.get("RISEX_API", "https://api.rise.trade")
    risex_web: str = os.environ.get("RISEX_WEB", "https://www.rise.trade")
    risex_bridge_api: str = os.environ.get("RISEX_BRIDGE_API", "https://api.bridge.risechain.com")
    rise_rpc: str = os.environ.get("RISE_RPC", "https://rpc.risechain.com")
    # Veranta (ex-Avantis, Base, USDC). Live only for these user ids until it's
    # tested ("*" = everyone).
    veranta_live: bool = _b("VERANTA_LIVE", True)
    veranta_users: str = os.environ.get("VERANTA_USERS", "1").strip()
    veranta_txb: str = os.environ.get("VERANTA_TXB", "https://tx-builder.veranta.xyz")
    veranta_api: str = os.environ.get("VERANTA_API", "https://prod-api.veranta.xyz")
    veranta_data: str = os.environ.get("VERANTA_DATA", "https://data.veranta.xyz")
    veranta_feed: str = os.environ.get("VERANTA_FEED", "https://feed-v3.veranta.xyz")
    base_rpc: str = os.environ.get("BASE_RPC", "https://mainnet.base.org")
    # Katana Perps (Katana chain, vbUSDC). Needs our own API account's key and
    # secret (Katana Perps web app -> API keys, scopes Read + Trade + Withdraw).
    katana_api: str = os.environ.get("KATANA_API", "https://api-perps.katana.network")
    katana_api_key: str = os.environ.get("KATANA_API_KEY", "").strip()
    katana_api_secret: str = os.environ.get("KATANA_API_SECRET", "").strip()
    katana_live: bool = _b("KATANA_LIVE", True)
    katana_users: str = os.environ.get("KATANA_USERS", "1").strip()
    katana_rpc: str = os.environ.get("KATANA_RPC", "https://rpc.katana.network")
    solana_rpc: str = os.environ.get("SOLANA_RPC", "https://api.mainnet-beta.solana.com")
    # base58 Solana keypair that pays Pacifica deposit tx fees (gas sponsorship)
    solana_fee_payer_key: str = os.environ.get("SOLANA_FEE_PAYER_KEY", "")

    # Paper-mode simulation. Rail delays are the measured/documented ones,
    # multiplied by this factor so a demo does not stall for minutes.
    paper_time_scale: float = _f("PAPER_TIME_SCALE", 0.25)
    paper_faucet_usd: float = _f("PAPER_FAUCET_USD", 1000)

    arbitrum_rpc: str = os.environ.get("ARBITRUM_RPC", "https://arb1.arbitrum.io/rpc")
    relay_api: str = os.environ.get("RELAY_API", "https://api.relay.link")
    relay_api_key: str = os.environ.get("RELAY_API_KEY", "")
    hl_api: str = os.environ.get("HL_API", "https://api.hyperliquid.xyz")
    lighter_api: str = os.environ.get("LIGHTER_API", "https://mainnet.zklighter.elliot.ai")

    @property
    def live(self) -> bool:
        return self.mode == "live"


settings = Settings()

ARB_USDC = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"
ARBITRUM_CHAIN_ID = 42161
HL_CHAIN_ID = 1337          # Relay's id for HyperCore
HL_PERPS_USDC = "0x00000000000000000000000000000000"
LIGHTER_CHAIN_ID = 3586256  # Relay's id for Lighter
LIGHTER_PERPS_USDC = "0"
