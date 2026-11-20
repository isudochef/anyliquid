# Perps aggregator — MVP

Log in with email, get a trading account on several perp DEXs behind one cash
balance, and trade any market. A router picks the venue and moves cash into it
just in time. Built from `plan/Perp aggregator build brief.md`. Venue access
follows `../funding-rate-arbitrage/scanner`: Python, ccxt, and the official
lighter-sdk.

**Venues:** Hyperliquid (including the trade.xyz and other HIP-3 stock/FX
markets), Lighter, Pacifica and Aster. That is 679 markets, 239 of them listed
on more than one venue.

| | Paper mode (default) | Live mode |
|---|---|---|
| Prices, order books, funding | real, from all 4 venues via ccxt | real |
| Transfer fees and ETAs | real Relay quotes; brief's figures where Relay has no route | real |
| Onboarding consent | real wallet signatures, verified on the server | real, sent to the venue |
| Venue accounts, fills, transfers | simulated; fills walk the real book | real on Hyperliquid, Lighter and Aster |
| Pacifica | simulated | built, off until `PACIFICA_LIVE=true` (closed beta) |

## Run it

```bash
# API
cd server
/opt/homebrew/bin/python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env            # defaults to paper mode, dev login
.venv/bin/uvicorn app.main:app --port 8000

# Web (second terminal)
cd web && npm install && npm run dev   # http://localhost:5173
```

Open the app, continue with any email, click **Add test cash**, pick a market and
go long or short. Alternatively run `npm run build` once and use
http://localhost:8000; the API serves `web/dist`.

Checks:

```bash
cd server
.venv/bin/python -m pytest -q tests               # offline unit tests
.venv/bin/python scripts/e2e_paper.py             # full flow against a running server
.venv/bin/python scripts/live_smoke.py            # live HL/Lighter/Aster/Pacifica/Relay APIs with throwaway keys; moves no money
```

## How it works

**Live order books** (`server/app/venues/live_feed.py`, `GET /api/live/{asset}`,
server-sent events). For the selected asset, every venue's book plus mark,
index, basis, spread, funding, next funding, open interest, 24h volume and depth
within 1%. Lighter, Pacifica and Aster books stream over WebSocket; Hyperliquid
is polled every 0.5 s because its l2Book WebSocket pushed only every 2 to 12 s.
One upstream feed per asset is shared by all viewers and stops 30 s after the
last one leaves.

**How cash moves and each venue executes:** [docs/execution.md](docs/execution.md).

```
browser (Privy embedded wallet / dev wallet)
  │  login: signs a nonce once ─────────────► auth.py (session token)
  │  trade: POST /api/trade ─────────────────► jobs.py ── router.py (pick venue)
  │  ◄── job asks for a signature / txs ─────     │        ├─ market_data.py  (ccxt, all venues)
  │      (silent with Privy showWalletUIs=false)  │        └─ rails.py        (live Relay quotes)
  │  ──► results ────────────────────────────►    ├─ fund:    rail → venue account
  │                                               ├─ onboard: agent key approval (once per venue)
  │                                               └─ order:   paper.py | hyperliquid_live.py | lighter_live.py
```

- **Siloed margin behind one balance** (brief §2). Each venue has its own
  account, and collateral on one venue cannot margin another. Cash is "Cash"
  (USDC on Arbitrum, the hub). The "Under the hood" tab shows each venue's
  account, every money movement, and every order.
- **Routing** (`server/app/router.py`). Every venue listing the asset gets a
  route: fill price from walking its live book, trading and builder fees, and
  the transfer fee (including any pull from another venue). The best venue is
  the one with the lowest **fees + fill price**, compared across venues, which
  is exactly what the trade card shows. Funding and time to ready are shown but
  not ranked (`ROUTER_WAIT_COST_PER_S` can add waiting back in). A venue where
  you already hold the asset always wins, so one asset never ends up split
  across venues. The user sees one recommended venue; "Other venues" lists the
  rest with how much more each costs, and picking one opens its live order book.
- **Keys** (brief §3.1). The user's wallet only ever signs consent (approveAgent
  and builder fee on Hyperliquid, API-key registration on Lighter), withdrawals
  to its own address, and deposit transactions. The server holds per-user
  trade-only keys, encrypted at rest. Neither of those keys can withdraw to
  another address.
- **Lighter onboarding** is split-signed. The Go signer builds the
  `ChangePubKey` transaction, the user's wallet `personal_sign`s its
  `messageToSign`, and the server attaches it as `L1Sig`.

## Findings so far (measured 2026-11-15)

| | Result |
|---|---|
| Relay, Arbitrum USDC → Hyperliquid perps | **$0** relayer fee on both $20 and $300; ~1–2 s |
| Relay, Arbitrum USDC → existing Lighter account | ~0.01% ($0.02 on $20, $0.10 on $1,000) |
| Relay → Lighter for a new user | not possible: Relay needs an account index, not an address. A non-existent index quoted $3.62. |
| Lighter first deposit | `POST /api/v1/createIntentAddress` returns a per-user Arbitrum address; a plain USDC transfer to it creates the account (minutes). After that, Relay (seconds). |
| Hyperliquid onboarding payloads | real API rejects with "Must deposit before performing actions. User: <our address>", so our EIP-712 payloads and signatures recover correctly |
| ccxt Hyperliquid defaults | approves **ccxt's** builder (`0x6530…`) and sets referral `CCXT1` with the user's key. Disabled here via `refSet`, `approvedBuilderFee`, `builder` and `feeInt`. |
| ccxt `fetch_funding_rates` (Hyperliquid) | leaves out HIP-3 markets; filled from native `metaAndAssetCtxs` per DEX |
| Routing | On a first trade, Hyperliquid's one-time $1 activation fee usually makes Pacifica or Lighter win small orders. Whether one-time costs should be spread over expected future trades is a product decision. |

## Before turning on live mode

1. Create a Privy app with email login and Ethereum embedded wallets. Set
   `PRIVY_APP_ID`, a real `SERVER_SECRET`, and `APP_MODE=live`.
2. **Gas (our own gasless deposits).** Users never need ETH. The wallet signs
   one USDC authorization; our relayer submits it to the `GaslessDeposit`
   contract (`contracts/`), which makes the deposit and takes the measured gas
   cost in USDC. Set `FEE_ADDRESS` and `RELAYER_KEY` (fund it with a little ETH
   on Arbitrum), run `server/scripts/deploy_gasless.py --send`, then set
   `GASLESS_FORWARDER`. Test first with `server/scripts/gasless_fork_test.py`
   (Arbitrum mainnet fork, needs Foundry). Without it, the wallet pays its own gas.
3. Optional revenue: `HL_BUILDER_ADDRESS` (needs ≥100 USDC in its perps account).
4. Start with `MAX_TRADE_USD` small and watch the first trade on each venue,
   as with the scanner's first live runs.

## Not built yet

- GRVT. ccxt has no `fetch_funding_rates` for it, so it needs a per-symbol read
  like the scanner's; its rail is Rhino.fi, which needs API access.
- Live withdrawal from Pacifica. Hyperliquid (Relay, ~$0.005), Lighter (Relay,
  $1 Lighter fee + ~0.1%) and Aster (own withdrawal, $0.51) are built.
- Venue-to-venue moves out of Lighter, Aster and Pacifica. Free collateral on
  Hyperliquid already funds trades on other venues (Relay back to cash, ~1 s).
- Policy-scoped master key (Privy/Turnkey policies) for server-initiated
  withdrawals, operator float for Aster and ApeX, and liquidation and funding
  accrual in the paper simulation.
- HIP-3 live orders are off by default (`HL_HIP3_LIVE`) until unified-account
  mode is verified on a funded account.
