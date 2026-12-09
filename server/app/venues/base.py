"""Shared shapes for venue account state and fills."""

from dataclasses import asdict, dataclass, field


def epoch_s(x) -> float:
    """A unix time in s, ms, us or ns -> seconds (RISEx sends ns, Lighter ms)."""
    t = float(x or 0)
    while t > 1e11:
        t /= 1000
    return t


@dataclass
class Position:
    venue: str
    asset: str
    symbol: str
    size: float              # signed base qty, + long
    entry: float
    mark: float | None
    leverage: float | None = None
    liq_price: float | None = None
    margin: float | None = None        # collateral backing this position, as the venue reports it
    margin_mode: str | None = None     # "cross" | "isolated"
    funding: float | None = None       # funding since open, user's view: + received, - paid

    @property
    def notional(self) -> float:
        return abs(self.size) * (self.mark or self.entry)

    @property
    def upnl(self) -> float:
        return self.size * ((self.mark or self.entry) - self.entry)

    def to_dict(self) -> dict:
        d = asdict(self)
        margin = self.margin if self.margin else \
            (self.notional / self.leverage if self.leverage else None)
        d.update(side="long" if self.size > 0 else "short", notional=self.notional,
                 upnl=self.upnl, margin=margin,
                 roe=(self.upnl / margin * 100) if margin else None)
        return d


@dataclass
class AccountState:
    venue: str
    exists: bool
    equity: float = 0.0
    free: float = 0.0            # free collateral usable for a new order / withdrawal
    positions: list = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict:
        return {"venue": self.venue, "exists": self.exists, "equity": self.equity,
                "free": self.free, "error": self.error,
                "positions": [p.to_dict() for p in self.positions]}


@dataclass
class Fill:
    ok: bool
    size: float = 0.0          # base qty filled (unsigned)
    avg_px: float | None = None
    fee: float = 0.0           # venue fee
    builder_fee: float = 0.0   # our revenue
    ref: str | None = None
    error: str | None = None
    raw: dict | None = None
