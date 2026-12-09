"""Keeps the app's gas wallets topped up from one place.

The relayer (RELAYER_KEY) pays ETH on Arbitrum for gasless deposits and
collects the users' network fees back in USDC. It also drips MON (Perpl on
Monad), BNB (Aster's BNB Chain exit) and ETH on Robinhood Chain (Arcus exit),
and the Solana sponsor
(SOLANA_FEE_PAYER_KEY) pays Pacifica's Solana fees. Every REFILL_EVERY_S:

  1. collected USDC >= USDC_SWEEP -> swapped to ETH on Arbitrum (Relay), so the
     fees users pay go back into the gas they paid for
  2. MON / BNB / RH_ETH / SOL below their floor -> bridged from the relayer's ETH, as
     long as the ETH left stays above ETH_RESERVE
  3. ETH below ETH_LOW -> logged as an error and shown on /api/ops/gas

So only the relayer's Arbitrum balance ever needs topping up by hand (ETH, or
USDC that step 1 converts).
"""

import asyncio
import logging

import time

import httpx

from . import cash, gasless, maintenance, rails
from .config import ARB_USDC, ARBITRUM_CHAIN_ID, settings
from .evm_chain import BASE, BSC, KATANA, MONAD, ROBINHOOD

log = logging.getLogger("refill")

REFILL_EVERY_S = 300
USDC_SWEEP = 1.0              # $ of collected USDC worth converting (Relay charges ~$0.02)
ETH_RESERVE = 0.0006          # gasless deposits refuse below 0.0005; never bridge below this
ETH_LOW = 0.0008              # alert threshold
NATIVE = "0x0000000000000000000000000000000000000000"
SOLANA_CHAIN_ID, SOL_NATIVE = 792703809, "11111111111111111111111111111111"

# chain -> (floor in native units, $ to send when below it)
TARGETS = {
    "MON": (3.0, 0.25),        # a Perpl drip is 0.2 MON (~$0.002)
    "BNB": (0.0002, 0.50),     # an Aster BSC exit drip is 0.00002 BNB
    "RH_ETH": (0.0001, 0.50),  # an Arcus exit drip is 0.00002 ETH on Robinhood Chain
    "BASE_ETH": (0.00005, 0.50),  # a Veranta setup / exit drip is 0.00001 ETH on Base
    "KAT_ETH": (0.00005, 0.50),   # a Katana Perps exit drip is 0.00001 ETH on Katana
    "SOL": (0.012, 1.50),      # first-deposit top-up 0.003 SOL + fees
}

status: dict = {"checked_at": None, "balances": {}, "actions": [], "low": False}


def _sponsor() -> str | None:
    if not settings.solana_fee_payer_key:
        return None
    from solders.keypair import Keypair
    return str(Keypair.from_base58_string(settings.solana_fee_payer_key).pubkey())


async def _sol_balance(addr: str) -> float:
    async with httpx.AsyncClient(timeout=15) as c:
        r = (await c.post(settings.solana_rpc, json={"jsonrpc": "2.0", "id": 1, "method": "getBalance",
                                                     "params": [addr]})).json()
    return r["result"]["value"] / 1e9


async def _usdc(addr: str) -> float:
    return await rails.arbitrum_usdc_balance(addr)


async def balances() -> dict:
    r = gasless.relayer()
    sponsor = _sponsor()
    eth, usdc, mon, bnb, rh, base, kat, sol = await asyncio.gather(
        r.eth_balance(), _usdc(r.address), MONAD.native_balance(r.address),
        BSC.native_balance(r.address), ROBINHOOD.native_balance(r.address),
        BASE.native_balance(r.address), KATANA.native_balance(r.address),
        _sol_balance(sponsor) if sponsor else asyncio.sleep(0, None),
        return_exceptions=True)
    ok = lambda v: None if isinstance(v, Exception) else v
    return {"ETH": ok(eth), "USDC": ok(usdc), "MON": ok(mon), "BNB": ok(bnb), "RH_ETH": ok(rh),
            "BASE_ETH": ok(base), "KAT_ETH": ok(kat), "SOL": ok(sol)}


async def _bridge(origin_currency: str, amount_units: int, dest_chain: int, dest_currency: str,
                  recipient: str, label: str) -> str:
    """Relay from the relayer's Arbitrum balance; returns the request id once filled."""
    r = gasless.relayer()
    body = {"user": r.address, "recipient": recipient, "originChainId": ARBITRUM_CHAIN_ID,
            "destinationChainId": dest_chain, "originCurrency": origin_currency,
            "destinationCurrency": dest_currency, "amount": str(amount_units),
            "tradeType": "EXACT_INPUT"}
    headers = {"x-api-key": settings.relay_api_key} if settings.relay_api_key else {}
    async with httpx.AsyncClient(timeout=20) as c:
        q = (await c.post(f"{settings.relay_api}/quote/v2", json=body, headers=headers)).json()
    if "steps" not in q:
        raise RuntimeError(f"relay quote for {label}: {q.get('message', q)}")
    rid = None
    for step in q["steps"]:
        rid = step.get("requestId") or rid
        for it in step["items"]:
            d = it["data"]
            rc = await r.send(d["to"], d["data"], value=int(d.get("value") or 0))
            if int(rc["status"], 16) != 1:
                raise RuntimeError(f"{label}: {step['id']} reverted {rc['transactionHash']}")
    t0 = time.time()
    while rid and time.time() - t0 < 120:
        s = await cash.relay_status(rid)
        if s == "success":
            break
        if s in ("refund", "failure"):
            raise RuntimeError(f"{label}: Relay {s}")
        await asyncio.sleep(2)
    out = q["details"]["currencyOut"]
    log.info("refill %s: %s %s (request %s)", label, out.get("amountFormatted"),
             out.get("currency", {}).get("symbol"), rid)
    return rid or ""


async def tick() -> dict:
    r = gasless.relayer()
    bal = await balances()
    actions = []
    eth_px = await rails.usd_price("ETH")
    # 1. users' network fees (USDC) back into ETH
    if bal["USDC"] and bal["USDC"] >= USDC_SWEEP:
        units = int(bal["USDC"] * 1e6)
        await _bridge(ARB_USDC, units, ARBITRUM_CHAIN_ID, NATIVE, r.address, "USDC -> ETH")
        actions.append(f"swapped {units / 1e6:.2f} USDC to ETH")
        bal["ETH"] = await r.eth_balance()
    # 2. other chains' gas from ETH
    sponsor = _sponsor()
    dests = {"MON": (MONAD.chain_id, NATIVE, r.address), "BNB": (BSC.chain_id, NATIVE, r.address),
             "RH_ETH": (ROBINHOOD.chain_id, NATIVE, r.address),
             "BASE_ETH": (BASE.chain_id, NATIVE, r.address),
             "KAT_ETH": (KATANA.chain_id, NATIVE, r.address),
             "SOL": (SOLANA_CHAIN_ID, SOL_NATIVE, sponsor)}
    for sym, (floor, usd) in TARGETS.items():
        have, (chain, cur, to) = bal.get(sym), dests[sym]
        if have is None or to is None or have >= floor:
            continue
        if not eth_px or bal["ETH"] is None:
            continue
        wei = int(usd / eth_px * 1e18)
        if bal["ETH"] - wei / 1e18 < ETH_RESERVE:
            actions.append(f"{sym} low ({have:g}) but ETH can't spare ${usd:.2f}")
            continue
        try:
            await _bridge(NATIVE, wei, chain, cur, to, f"ETH -> {sym}")
            actions.append(f"sent ${usd:.2f} of ETH to {sym}")
            bal["ETH"] -= wei / 1e18
        except Exception as e:
            actions.append(f"{sym} refill failed: {e}")
            log.warning("refill %s failed: %s", sym, e)
    bal = await balances() if actions else bal
    low = bal["ETH"] is not None and bal["ETH"] < ETH_LOW
    if low:
        log.error("relayer %s low on ETH: %.6f (gasless stops below 0.0005); top it up with "
                  "ETH or USDC on Arbitrum", r.address, bal["ETH"])
    status.update(checked_at=time.time(), balances=bal, low=low,
                  actions=(actions + status["actions"])[:20] if actions else status["actions"])
    return status


async def run() -> None:
    while True:
        if not maintenance.paused():                 # no new transfers while a deploy waits
            maintenance.refill_busy = True
            try:
                await tick()
            except Exception as e:                   # never let the loop die
                log.warning("refill tick failed: %s", e)
            finally:
                maintenance.refill_busy = False
        await asyncio.sleep(REFILL_EVERY_S)


def enabled() -> bool:
    return settings.live and bool(settings.relayer_key)
