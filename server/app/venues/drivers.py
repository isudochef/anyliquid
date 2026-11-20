"""Live driver per venue (see driver.py for the interface)."""

from .aster_live import AsterDriver
from .driver import VenueDriver
from .hyperliquid_live import HyperliquidDriver
from .lighter_live import LighterDriver
from .pacifica_live import PacificaDriver

DRIVERS = (HyperliquidDriver, LighterDriver, AsterDriver, PacificaDriver)


def build(hub) -> dict[str, VenueDriver]:
    return {d.id: d(hub) for d in DRIVERS}
