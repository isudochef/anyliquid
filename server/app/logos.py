"""Asset logos, resolved server-side and cached on disk.

The browser only ever asks our API (/api/logo/{asset}); we try public icon
sources in order and keep the first real image. Sources return HTML with a 200
for unknown names (SPA fallbacks), so only image/* bodies count.

    1. Hyperliquid app icons, by the HL-native name (covers HIP-3: xyz:TSLA)
    2. Hyperliquid app icons, by the plain ticker (minus 1000/k prefixes)
    3. Gate's coin icon CDN (broadest coverage of small caps; 403 for unknowns)
    4. cryptocurrency-icons (jsdelivr), colour SVG
    5. FinancialModelingPrep stock logos, for stocks / FX / commodities
Commodities, indices and FX pairs named differently on other venues are mapped
to Hyperliquid's own icons first (XAU -> xyz:GOLD, US100 -> xyz:XYZ100, ...).

Misses are remembered too, so an unknown ticker costs one lookup a day.
"""

import asyncio
import hashlib
import re
import time
from pathlib import Path

import httpx

CACHE = Path(__file__).resolve().parent.parent / ".logo_cache"
MISS_TTL_S = 86400
_SAFE = re.compile(r"^[A-Za-z0-9:_.\-]{1,40}$")
_locks: dict[str, asyncio.Lock] = {}
_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=8, follow_redirects=True,
                                    headers={"user-agent": "Mozilla/5.0"})
    return _client


def _base(ticker: str) -> str:
    t = ticker
    if t.startswith("1000") and len(t) > 4:
        t = t[4:]
    elif t.startswith("k") and t[1:].isupper():
        t = t[1:]
    return t


ALIASES = {   # other venues' tickers -> Hyperliquid icon names (verified to exist)
    "XAU": "xyz:GOLD", "GOLD": "xyz:GOLD", "XAUT": "xyz:GOLD", "PAXG": "xyz:GOLD",
    "XAG": "xyz:SILVER", "SILVER": "xyz:SILVER",
    "WTI": "xyz:CL", "CL": "xyz:CL", "BZ": "xyz:BRENTOIL", "BRENT": "xyz:BRENTOIL",
    "XPT": "xyz:PLATINUM", "US100": "xyz:XYZ100", "QQQ": "xyz:XYZ100", "NDX": "xyz:XYZ100",
    "US500": "xyz:SP500", "SPY": "xyz:SP500", "SPX": "xyz:SP500",
    "EURUSD": "xyz:EUR", "USDJPY": "xyz:JPY",
}


def candidates(asset: str, hl_native: str | None, tradfi: bool) -> list[str]:
    base = _base(asset)
    urls = []
    if asset in ALIASES:
        urls.append(f"https://app.hyperliquid.xyz/coins/{ALIASES[asset]}.svg")
    if hl_native:
        urls.append(f"https://app.hyperliquid.xyz/coins/{hl_native}.svg")
    for n in dict.fromkeys([asset, base]):
        urls.append(f"https://app.hyperliquid.xyz/coins/{n}.svg")
    if not tradfi and base.isascii():
        urls.append(f"https://icon.gateimg.com/images/coin_icon/64/{base.lower()}.png")
        urls.append(f"https://cdn.jsdelivr.net/npm/cryptocurrency-icons@0.18.1/svg/color/{base.lower()}.svg")
    else:
        urls.append(f"https://financialmodelingprep.com/image-stock/{base.upper()}.png")
    return urls


def _paths(asset: str) -> tuple[Path, Path, Path]:
    key = hashlib.sha1(asset.encode()).hexdigest()[:16]
    return CACHE / f"{key}.svg", CACHE / f"{key}.png", CACHE / f"{key}.miss"


def _is_image(r: httpx.Response) -> str | None:
    ct = r.headers.get("content-type", "").split(";")[0].strip()
    if r.status_code != 200 or not ct.startswith("image/") or len(r.content) < 100:
        return None
    if ct == "image/svg+xml":
        body = r.content.lower()
        if b"<script" in body or b"onload=" in body or b"javascript:" in body:
            return None                     # never serve active SVG content
    return ct


async def get(asset: str, hl_native: str | None, tradfi: bool) -> tuple[bytes, str] | None:
    if not _SAFE.match(asset):
        return None
    svg, png, miss = _paths(asset)
    for p, ct in ((svg, "image/svg+xml"), (png, "image/png")):
        if p.exists():
            return p.read_bytes(), ct
    if miss.exists() and time.time() - miss.stat().st_mtime < MISS_TTL_S:
        return None
    lock = _locks.setdefault(asset, asyncio.Lock())
    async with lock:
        for p, ct in ((svg, "image/svg+xml"), (png, "image/png")):
            if p.exists():
                return p.read_bytes(), ct
        CACHE.mkdir(exist_ok=True)
        for url in candidates(asset, hl_native, tradfi):
            try:
                r = await _http().get(url)
            except httpx.HTTPError:
                continue
            ct = _is_image(r)
            if ct in ("image/svg+xml", "image/png"):
                (svg if ct == "image/svg+xml" else png).write_bytes(r.content)
                miss.unlink(missing_ok=True)
                return r.content, ct
        miss.touch()
        return None
