"""Versioned OFFLINE experiments. Not registered in engine or live strategy registries.

Public scanner inspiration is not the creator's undisclosed Y-pattern.
All exits use completed closes and subsequent-bar execution via PaperPortfolio.
"""
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import mean

from backend.app.market import NY, calendar
from backend.app.strategies import Signal, features

CONTEXTS = {
    "SOXL": ("QQQ", "SMH", "NVDA", "AMD", "AVGO"),
    "TQQQ": ("QQQ", "SPY", "MSFT", "AAPL", "NVDA"),
}


def read_daily(raw, symbol):
    """Use vendor close, not adjusted-close mixing; retain gaps for fail-closed checks."""
    result = raw["chart"]["result"][0]
    if result["meta"]["symbol"] != symbol:
        raise ValueError("DAILY_SYMBOL_MISMATCH")
    times = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    if len(times) != len(closes):
        raise ValueError("DAILY_LENGTH_MISMATCH")
    rows = []
    seen = set()
    for t, close in zip(times, closes):
        day = datetime.fromtimestamp(t, timezone.utc).astimezone(NY).date().isoformat()
        if day in seen:
            raise ValueError("DAILY_DUPLICATE")
        seen.add(day)
        if close is None:
            continue
        if not math.isfinite(close) or close <= 0:
            raise ValueError("DAILY_INVALID_CLOSE")
        rows.append({"day": day, "close": float(close)})
    if rows != sorted(rows, key=lambda r: r["day"]):
        raise ValueError("DAILY_NOT_SORTED")
    return rows


def ema_series(xs, period):
    out = [xs[0]]
    for x in xs[1:]:
        out.append(out[-1] + 2 / (period + 1) * (x - out[-1]))
    return out


class ReboundV1:
    """Own adaptation: daily recovery prerequisite plus intraday trend confirmation.

    >=60 consecutive completed daily bars; 5/20/5 MACD cross on previous session;
    prior 10-day minimum close/SMA15 <=95%; minute close>VWAP, EMA9>20,
    volume ratio>=1.2 and nonnegative market/basket momentum. No SELL signal;
    price exits, session-close and account limits are managed by the shared portfolio.
    """
    name = "rebound_v1"

    def __init__(self, symbol, daily, *, disparity_limit=95.0):
        if symbol not in CONTEXTS or disparity_limit not in (85.0, 95.0):
            raise ValueError("UNREGISTERED_REBOUND_VARIANT")
        self.symbol, self.daily, self.disparity_limit = symbol, daily, disparity_limit
        self.cache = {}
        self.audit = {"evaluated_days": {}, "candidate_bars": 0, "waiting_reasons": {}}

    def daily_gate(self, day):
        if day in self.cache:
            return self.cache[day]
        prior = [r for r in self.daily if r["day"] < day]
        cal = calendar()
        expected = str(cal.previous_session(day).date()) if cal.is_session(day) else None
        result = {"ready": False, "eligible": False, "asof": prior[-1]["day"] if prior else None}
        if len(prior) >= 60 and result["asof"] == expected:
            # EMA seed is fixed at the first available row. Do not silently bridge missing days.
            days = [str(x.date()) for x in cal.sessions_in_range(prior[0]["day"], expected)]
            if days == [r["day"] for r in prior]:
                xs = [r["close"] for r in prior]
                fast, slow = ema_series(xs, 5), ema_series(xs, 20)
                macd = [a - b for a, b in zip(fast, slow)]
                line = ema_series(macd, 5)
                low = min(xs[i] / mean(xs[i - 14:i + 1]) * 100
                          for i in range(len(xs) - 11, len(xs) - 1))
                cross = macd[-1] > line[-1] and macd[-2] <= line[-2]
                result.update(ready=True, cross=cross, prior10_min_disparity=low,
                              eligible=cross and low <= self.disparity_limit)
        self.cache[day] = result
        self.audit["evaluated_days"][day] = result.copy()
        return result

    def generate_signal(self, history, holding=False):
        from backend.app.domain import timestamp

        bars = history.get(self.symbol, [])
        if not bars:
            return Signal(self.name, "WAIT", 0, ["TARGET_DATA_MISSING"], {}, "")
        bar = bars[-1]
        gate = self.daily_gate(timestamp(bar.time).astimezone(NY).date().isoformat())
        f = features(history, self.symbol, CONTEXTS[self.symbol])
        reason = "HOLD_FOR_EXIT_POLICY" if holding else (
            "DAILY_HISTORY_INCOMPLETE" if not gate["ready"] else
            "DAILY_RECOVERY_NOT_CONFIRMED" if not gate["eligible"] else
            "INTRADAY_CONTEXT_INCOMPLETE" if not f or not f["context_complete"] else
            "INTRADAY_RECOVERY_NOT_CONFIRMED"
        )
        buy = (not holding and gate["eligible"] and f and f["context_complete"]
               and f["price"] > f["vwap"] and f["ema9"] > f["ema20"]
               and f["volume_ratio"] >= 1.2 and f["momentum"] > 0
               and f["qqq_momentum"] >= 0 and f["smh_momentum"] >= 0
               and f["basket_momentum"] >= 0 and f["regime"] == "BULL_TREND")
        if buy:
            self.audit["candidate_bars"] += 1
            reason = "DAILY_RECOVERY_AND_INTRADAY_CONFIRMATION"
        else:
            counts = self.audit["waiting_reasons"]
            counts[reason] = counts.get(reason, 0) + 1
        return Signal(self.name, "BUY" if buy else "WAIT", 10 if buy else 0,
                      [reason], {**f, "daily": gate}, bar.time)


@dataclass(frozen=True)
class BreakEvenExit:
    """5/-3/+3 v1, either entry-price or modeled cost-covering break-even.

    State lives inside the position, survives serialization, and remains latched
    after a trigger until fully flat. A gap still can cause a loss.
    """
    cost_aware: bool = True
    version: str = "exit_5_3_3_v1"

    def evaluate(self, position, close, config):
        if not position["quantity"]:
            position.pop("research_exit", None)
            return None
        if config.stop_loss_pct != .03 or config.take_profit_pct != .05:
            raise ValueError("EXIT_AND_POSITION_RISK_MUST_MATCH")
        entry = position["average_price"]
        key = [self.version, self.cost_aware, position["entry_time"]]
        old = position.get("research_exit")
        if old is None or old["key"] != key:
            old = {"key": key, "armed": False, "stop": entry * .97, "trigger": None}
            position["research_exit"] = old
        # Partial entries cannot loosen an already established stop.
        old["stop"] = max(old["stop"], entry * .97)
        if old["trigger"]:
            return old["trigger"]
        if close >= entry * 1.03:
            old["armed"] = True
        if old["armed"]:
            stop = entry
            if self.cost_aware:
                # Entry average already contains buy spread/slippage. Model SELL once.
                # Use uncapped per-share fee, conservative under multiple partial exits.
                per_share_cost = position["entry_fees"] / position["quantity"]
                sell_factor = 1 - config.sell_commission - config.sec_fee
                execution_factor = 1 - config.spread_bps / 20000 - config.slippage_bps / 10000
                stop = (entry + per_share_cost + config.other_fees_per_share) / (
                    sell_factor * execution_factor)
            old["stop"] = max(old["stop"], stop)
        if close <= old["stop"]:
            old["trigger"] = ("COST_BREAK_EVEN_ON_CLOSE" if self.cost_aware else "ENTRY_BREAK_EVEN_ON_CLOSE") \
                if old["armed"] else "STOP_LOSS_ON_CLOSE"
        elif close >= entry * 1.05:
            old["trigger"] = "TAKE_PROFIT_ON_CLOSE"
        return old["trigger"]
