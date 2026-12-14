from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from statistics import mean, pstdev

from backend.app.domain import Bar, timestamp
from backend.app.market import NY, session


def ema(xs: list[float], period: int) -> float:
    value = xs[0]
    for x in xs[1:]:
        value += 2 / (period + 1) * (x - value)
    return value


def continuous_window(bars: list[Bar], count: int, end, max_lag=0) -> bool:
    if len(bars) < count:
        return False
    xs = bars[-count:]
    times = [timestamp(x.time) for x in xs]
    return (
        all(t.astimezone(NY).date() == end.astimezone(NY).date() for t in times)
        and 0 <= (end - times[-1]).total_seconds() <= max_lag
        and all((b - a).total_seconds() == 60 for a, b in zip(times, times[1:]))
    )


DEFAULT_CONTEXT = ("QQQ", "SMH", "NVDA", "AMD", "AVGO")


def features(history: dict[str, list[Bar]], target_symbol="SOXL", context_symbols=DEFAULT_CONTEXT) -> dict:
    if len(context_symbols) != 5:
        raise ValueError("FIVE_CONTEXT_SYMBOLS_REQUIRED")
    bs = history.get(target_symbol, [])
    if len(bs) < 21:
        return {}
    b = bs[-1]
    now = timestamp(b.time)
    if not continuous_window(bs, 21, now):
        return {}
    day = timestamp(b.time).astimezone(NY).date()
    today = [x for x in bs if timestamp(x.time).astimezone(NY).date() == day]
    total_volume = sum(x.volume for x in today)
    if total_volume <= 0:
        return {}
    vwap = sum((x.high + x.low + x.close) / 3 * x.volume for x in today) / total_volume
    closes = [x.close for x in today[-100:]]
    previous = [x for x in bs if timestamp(x.time).astimezone(NY).date() < day]
    prior_day = timestamp(previous[-1].time).astimezone(NY).date() if previous else None
    prior = [x for x in previous if timestamp(x.time).astimezone(NY).date() == prior_day]
    s = session(timestamp(b.time))
    opening = [
        x
        for x in today
        if "start" in s and 0 < (timestamp(x.time) - timestamp(s["start"])).total_seconds() <= 300
    ]
    previous_volume = sum(x.volume for x in today[:-1])
    previous_vwap = (
        sum((x.high + x.low + x.close) / 3 * x.volume for x in today[:-1]) / previous_volume
        if previous_volume > 0
        else None
    )
    f = {
        "target_symbol": target_symbol,
        "context_symbol_map": dict(zip(DEFAULT_CONTEXT, context_symbols)),
        "price": b.close,
        "vwap": vwap,
        "vwap_distance": (b.close / vwap - 1) * 100,
        "ema9": ema(closes, 9),
        "ema20": ema(closes, 20),
        "momentum": (b.close / bs[-6].close - 1) * 100,
        "volume_ratio": b.volume / max(1, mean(x.volume for x in bs[-21:-1])),
        "volatility": pstdev([closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]) * 100,
        "orb_high": max(x.high for x in opening) if len(opening) == 5 else None,
        "orb_low": min(x.low for x in opening) if len(opening) == 5 else None,
        "previous_high": max(x.high for x in prior) if prior else None,
        "previous_low": min(x.low for x in prior) if prior else None,
        "prior_high": max(x.high for x in bs[-21:-1]),
        "previous_vwap_distance": bs[-2].close / previous_vwap - 1 if previous_vwap else None,
        "opening_gap_pct": (today[0].open / previous[-1].close - 1) * 100 if previous else None,
    }
    available = True
    for symbol, actual in zip(DEFAULT_CONTEXT, context_symbols):
        xs = [x for x in history.get(actual, []) if timestamp(x.time) <= now]
        valid = continuous_window(xs, 6, now, max_lag=60)
        f[symbol.lower() + "_momentum"] = (xs[-1].close / xs[-6].close - 1) * 100 if valid else None
        available &= valid
    f["context_complete"] = available
    f["basket_momentum"] = mean(f[x + "_momentum"] for x in ("nvda", "amd", "avgo")) if available else None
    f["regime"] = (
        "HIGH_VOLATILITY"
        if f["volatility"] > 0.5
        else "LOW_VOLATILITY"
        if f["volatility"] < 0.04
        else "BULL_TREND"
        if f["ema9"] > f["ema20"] and b.close > vwap
        else "BEAR_TREND"
        if f["ema9"] < f["ema20"] and b.close < vwap
        else "SIDEWAYS"
    )
    if available and f["qqq_momentum"] < -0.4 and f["smh_momentum"] < -0.4:
        f["regime"] = "RISK_OFF"
    return f


@dataclass
class Signal:
    strategy_name: str
    signal: str
    signal_score: float  # Rule alignment, NOT a probability.
    reason: list[str]
    indicators: dict
    timestamp: str

    def dict(self):
        return asdict(self)


class Strategy(ABC):
    name: str

    @abstractmethod
    def generate_signal(self, history: dict[str, list[Bar]], holding: bool = False) -> Signal: ...


class RuleStrategy(Strategy):
    def __init__(self, name: str, threshold: float = 7, *, target_symbol="SOXL", context_symbols=DEFAULT_CONTEXT):
        self.name, self.threshold = name, threshold
        self.target_symbol, self.context_symbols = target_symbol, context_symbols

    def generate_signal(self, history, holding=False):
        f = features(history, self.target_symbol, self.context_symbols)
        t = history[self.target_symbol][-1].time if history.get(self.target_symbol) else ""
        if not f or not f["context_complete"]:
            return Signal(self.name, "WAIT", 0, ["완료 봉 21개와 보조 종목 데이터 대기"], f, t)
        bullish = f["regime"] not in ("RISK_OFF", "BEAR_TREND", "HIGH_VOLATILITY")
        checks = {
            f"{self.target_symbol} > VWAP": f["price"] > f["vwap"],
            "EMA 9 > EMA 20": f["ema9"] > f["ema20"],
            f"{self.context_symbols[0]} 모멘텀 양수": f["qqq_momentum"] > 0,
            f"{self.context_symbols[1]} 모멘텀 양수": f["smh_momentum"] > 0,
            "보조 종목 바스켓 모멘텀 양수": f["basket_momentum"] > 0,
            "거래량 1.2배 이상": f["volume_ratio"] >= 1.2,
        }
        score = round(sum(checks.values()) / len(checks) * 10, 1)
        conditions = {
            "opening_range": f["orb_high"] is not None
            and f["price"] > f["orb_high"]
            and f["volume_ratio"] > 1.2,
            "vwap_breakout": f["vwap_distance"] > 0
            and f["previous_vwap_distance"] is not None
            and f["previous_vwap_distance"] <= 0,
            "vwap_reversion": f["vwap_distance"] < -0.4 and f["momentum"] > 0 and f["regime"] == "SIDEWAYS",
            "momentum": f["momentum"] > 0.25 and f["basket_momentum"] > 0,
            "volume_breakout": f["volume_ratio"] > 1.8 and f["price"] > f["prior_high"],
            "volatility_breakout": f["price"] > f["prior_high"] and 0.15 < f["volatility"] < 0.5,
            "trend_following": f["ema9"] > f["ema20"] and f["momentum"] > 0 and f["price"] > f["vwap"],
            "multifactor": score >= self.threshold,
        }
        buy = (
            conditions.get(self.name, False)
            and bullish
            and f["qqq_momentum"] > -0.1
            and f["smh_momentum"] > -0.1
        )
        sell = holding and (
            f["regime"] in ("BEAR_TREND", "RISK_OFF")
            or (self.name == "vwap_reversion" and f["vwap_distance"] >= 0)
        )
        reasons = [("✓ " if ok else "· ") + label for label, ok in checks.items()]
        reasons.append("진입 규칙 충족" if buy else "진입 규칙 또는 시장 필터 미충족")
        return Signal(
            self.name, "SELL" if sell else "BUY" if buy and not holding else "WAIT", score, reasons, f, t
        )


NAMES = (
    "opening_range",
    "vwap_breakout",
    "vwap_reversion",
    "momentum",
    "volume_breakout",
    "volatility_breakout",
    "trend_following",
    "multifactor",
)
STRATEGIES = {name: RuleStrategy(name) for name in NAMES}
