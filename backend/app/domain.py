import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import lru_cache


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat()


@lru_cache(maxsize=20000)
def timestamp(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("Timezone offset required")
    return t.astimezone(timezone.utc)


@dataclass(frozen=True)
class Bar:
    symbol: str
    time: str  # UTC interval END, not start; closed bars only in strategies.
    open: float
    high: float
    low: float
    close: float
    volume: float
    source: str = "imported"

    def validate(self) -> None:
        timestamp(self.time)
        if not all(math.isfinite(x) and x > 0 for x in (self.open, self.high, self.low, self.close)):
            raise ValueError("INVALID_PRICE")
        if not math.isfinite(self.volume) or self.volume < 0:
            raise ValueError("INVALID_VOLUME")
        if self.high < max(self.open, self.close, self.low) or self.low > min(self.open, self.close):
            raise ValueError("INVALID_OHLC")

    def dict(self) -> dict:
        return asdict(self)
