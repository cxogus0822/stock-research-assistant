from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from backend.app.config import Settings


@dataclass
class Execution:
    quantity: int
    price: float
    fees: float
    slippage: float
    spread_cost: float


class ExecutionModel:
    def __init__(self, config: Settings):
        self.c = config

    def fill(
        self, side: str, quantity: int, reference: float, volume: float, bid=None, ask=None, limit=None
    ) -> Execution | None:
        q = min(quantity, int(volume * self.c.participation_rate))
        if q <= 0:
            return None
        direction = 1 if side == "BUY" else -1
        half = reference * self.c.spread_bps / 20000
        quote = ask if side == "BUY" else bid
        px = quote if quote is not None else reference + direction * half
        px += direction * reference * self.c.slippage_bps / 10000
        if limit is not None and ((side == "BUY" and px > limit) or (side == "SELL" and px < limit)):
            return None
        rate = self.c.buy_commission if side == "BUY" else self.c.sell_commission
        fees = q * px * rate
        if side == "SELL":
            fees += q * px * self.c.sec_fee + min(self.c.other_fees_cap, q * self.c.other_fees_per_share)
        return Execution(
            q,
            px,
            round(fees, 6),
            q * reference * self.c.slippage_bps / 10000,
            q * abs((quote if quote is not None else reference + direction * half) - reference),
        )

    def passive_fill(self, side, quantity, bar, limit, bid=None, ask=None):
        """Strict trade-through; bar approximation explicitly not a queue simulator.

        Fill at our limit, never at a more favorable unknown historical quote.
        Tick size/price already validated at placement. Remaining trade volume
        limits every partial fill, with no forced one-share minimum.
        """
        if limit is None:
            return None
        tick = bar.source == "toss_tick"
        crossed = (
            (bar.close < limit if tick else bar.low < limit)
            if side == "BUY"
            else (bar.close > limit if tick else bar.high > limit)
        )
        if not crossed:
            return None
        if tick and (bid is None or ask is None):
            return None
        q = min(quantity, int(bar.volume * self.c.participation_rate))
        if q <= 0:
            return None
        rate = self.c.buy_commission if side == "BUY" else self.c.sell_commission
        fees = q * limit * rate
        if side == "SELL":
            fees += q * limit * self.c.sec_fee + min(self.c.other_fees_cap, q * self.c.other_fees_per_share)
        # Signed implementation shortfall against the decision reference is
        # recorded separately by the portfolio, avoiding double subtraction.
        return Execution(q, limit, round(fees, 6), 0, 0)


class ExecutionPolicy:
    """Paper/replay pricing. Passive price does NOT guarantee broker post-only."""

    MODES = {"MARKET", "LIMIT_PASSIVE", "LIMIT_AGGRESSIVE"}

    def __init__(self, config):
        self.c = config

    def price(self, mode, side, bid, ask):
        import math

        if mode not in self.MODES:
            raise ValueError("INVALID_EXECUTION_MODE")
        if mode == "MARKET":
            return None
        if not all(math.isfinite(x) and x > 0 for x in (bid, ask)) or bid >= ask:
            raise ValueError("INVALID_ORDERBOOK")
        tick = Decimal(str(self.c.order_tick_size))
        b, a = Decimal(str(bid)), Decimal(str(ask))

        def floor(x):
            return (x / tick).to_integral_value(rounding=ROUND_FLOOR) * tick

        def ceil(x):
            return (x / tick).to_integral_value(rounding=ROUND_CEILING) * tick

        if mode == "LIMIT_PASSIVE":
            px = (
                min(floor(b + tick * self.c.passive_inside_ticks), ceil(a) - tick)
                if side == "BUY"
                else (max(ceil(a - tick * self.c.passive_inside_ticks), floor(b) + tick))
            )
        else:
            px = (
                ceil(a * Decimal(str(1 + self.c.slippage_bps / 10000)))
                if side == "BUY"
                else (floor(b * Decimal(str(1 - self.c.slippage_bps / 10000))))
            )
        if px <= 0:
            raise ValueError("INVALID_LIMIT")
        return float(px)

    def refresh_due(self, order, target, now):
        from backend.app.domain import timestamp

        return (
            order.get("execution_mode") == "LIMIT_PASSIVE"
            and order["status"] in {"SUBMITTED", "OPEN", "PARTIALLY_FILLED"}
            and order.get("refresh_count", 0) < self.c.maximum_refreshes
            and (now - timestamp(order["created"])).total_seconds() >= self.c.minimum_order_lifetime
            and abs(target - order["limit_price"]) + 1e-9 >= self.c.refresh_ticks * self.c.order_tick_size
        )
