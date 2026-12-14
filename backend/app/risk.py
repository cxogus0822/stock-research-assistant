import math

from backend.app.config import Settings
from backend.app.domain import timestamp
from backend.app.market import market_for_state
from backend.app.orders import ACTIVE


def projected_exposure(state, price, new_quantity=0):
    pending = sum(
        max(0, o["quantity"] - o["filled"])
        for o in state["orders"]
        if o["side"] == "BUY" and o["status"] in ACTIVE
    )
    held = state["position"]["quantity"]
    # Pending sells never offset an unconfirmed buy or reduce worst-case risk.
    return {
        "held_quantity": held,
        "pending_buy_quantity": pending,
        "projected_quantity": held + pending + new_quantity,
        "projected_notional": (held + pending + new_quantity) * price,
    }


class RiskManager:
    def __init__(self, settings: Settings):
        self.c = settings

    def quantity(self, equity: float, cash: float, price: float, invested=0) -> int:
        if not all(math.isfinite(x) for x in (equity, cash, price, invested)) or price <= 0:
            return 0
        buffer = 1 + (self.c.spread_bps / 2 + self.c.slippage_bps) / 10000 + self.c.buy_commission
        loss_per_share = (
            price
            * (
                self.c.stop_loss_pct
                + self.c.buy_commission
                + self.c.sell_commission
                + self.c.sec_fee
                + (self.c.spread_bps + 2 * self.c.slippage_bps) / 10000
            )
            + self.c.other_fees_per_share
        )
        return max(
            0,
            int(
                min(
                    max(0, equity * self.c.max_position_pct - invested) / (price * buffer),
                    max(0, equity * self.c.max_risk_per_trade - invested / price * loss_per_share)
                    / loss_per_share,
                    cash / (price * buffer),
                )
            ),
        )

    def check(
        self, state: dict, price: float, now, last_tick, connected: bool, quantity: int, pending: bool = False
    ) -> str | None:
        c = self.c
        if state["kill_level"]:
            return "KILL_SWITCH"
        if state["paused"]:
            return "ENTRIES_PAUSED"
        if not connected:
            return "WEBSOCKET_DISCONNECTED"
        if not last_tick or (now - timestamp(last_tick)).total_seconds() > c.stale_seconds:
            return "STALE_MARKET_DATA"
        if not math.isfinite(price) or price <= 0:
            return "INVALID_PRICE"
        if pending:
            return "PENDING_OR_UNKNOWN_ORDER"
        s = market_for_state(state, now)
        if s.get("error"):
            return s["error"]
        if not s["open"]:
            return "MARKET_CLOSED"
        if s["minutes_left"] <= c.no_entry_before_close_min:
            return "CLOSE_ENTRY_CUTOFF"
        eq = state["cash"] + state["position"]["quantity"] * price
        if state.get("daily_halted") or eq <= state["day_start_equity"] * (1 - c.max_daily_loss):
            return "MAX_DAILY_LOSS"
        if state["daily_entries"] >= c.max_trades_per_day:
            return "MAX_TRADES_PER_DAY"
        if state["consecutive_losses"] >= c.max_consecutive_losses:
            return "MAX_CONSECUTIVE_LOSSES"
        if (
            quantity <= 0
            or projected_exposure(state, price, quantity)["projected_notional"]
            > eq * c.max_position_pct + 1e-6
        ):
            return "MAX_POSITION_SIZE"
        if quantity * price * c.stop_loss_pct > eq * c.max_risk_per_trade:
            return "MAX_TRADE_RISK"
        return None
