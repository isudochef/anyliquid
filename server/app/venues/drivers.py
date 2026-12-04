"""Live driver per venue (see driver.py for the interface)."""

from .arcus_live import ArcusDriver
from .aster_live import AsterDriver
from .driver import VenueDriver
from .hyperliquid_live import HyperliquidDriver
from .lighter_live import LighterDriver
from .pacifica_live import PacificaDriver
from .perpl_live import PerplDriver
from .risex_live import RisexDriver
from .katana_live import KatanaDriver
from .veranta_live import VerantaDriver

DRIVERS = (HyperliquidDriver, LighterDriver, AsterDriver, PacificaDriver, PerplDriver,
           ArcusDriver, RisexDriver, VerantaDriver, KatanaDriver)


def build(hub) -> dict[str, VenueDriver]:
    return {d.id: d(hub) for d in DRIVERS}
