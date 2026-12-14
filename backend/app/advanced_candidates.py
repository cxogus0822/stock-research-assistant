"""Predeclared research candidates. No broker calls or live-strategy registration.

Opening range and closing momentum are adaptations, not reproductions of the
multi-stock / ETF papers linked in docs/advanced-research-ko.md.
"""

from dataclasses import dataclass
from datetime import timedelta

from backend.app.domain import timestamp
from backend.app.market import NY, aggregate, session
from backend.app.research_candidates import CANDIDATES, make_strategy
from backend.app.strategies import DEFAULT_CONTEXT, Signal, ema


@dataclass(frozen=True)
class AdvancedCandidate:
    id: str
    label: str
    kind: str
    exit_policy: str = "signal"
    cooldown: int = 15
    opening_minutes: int = 0
    trailing_pct: float = 0.008
    activation_pct: float = 0
    max_entries: int = 2
    buffer_pct: float = 0.001
    confirmations: int = 2


ADVANCED_CANDIDATES = (
    AdvancedCandidate("corrected", "기준 · 지표 수정 기존 전략", "baseline", "fixed", 0, max_entries=5),
    AdvancedCandidate("trend_15_trailing", "기준 · 기존 15분봉 추적 청산", "baseline", "trailing", 10, max_entries=5),
    AdvancedCandidate("trend15_patient", "15분봉 · 수익 발생 후 넓은 추적 청산", "baseline", "trailing", 10,
                      trailing_pct=0.016, activation_pct=0.008, max_entries=5),
    AdvancedCandidate("early5_signal", "빠른 5분봉 추세 · 추세 이탈 청산", "early"),
    AdvancedCandidate("early5_trailing", "빠른 5분봉 추세 · 추적 청산", "early", "trailing"),
    *(AdvancedCandidate(f"orb{n}_{policy}", f"장 초반 {n}분 돌파 · " +
                        ("추세 이탈 청산" if policy == "signal" else "추적 청산"),
                        "orb", policy, opening_minutes=n)
      for n in (15, 30) for policy in ("signal", "trailing")),
    AdvancedCandidate("channel20", "직전 20분 고점 돌파 · 10분 저점 청산", "channel"),
    AdvancedCandidate("pullback5", "상승 추세 눌림목 회복", "pullback"),
    AdvancedCandidate("vwap_reclaim", "당일 평균가격 회복 · 비용 여유 확인", "reclaim"),
    AdvancedCandidate("closing_momentum", "장 후반 30분 상승 지속", "closing", max_entries=1),
    AdvancedCandidate("opening_hold", "첫 30분 동반 상승 · 추세 유지", "opening", max_entries=1),
)


def configure(candidate, config):
    return config.model_copy(update={
        "data_source": "demo", "paper_execution_mode": "MARKET",
        "paper_exit_policy": candidate.exit_policy,
        "paper_reentry_cooldown_minutes": candidate.cooldown,
        "paper_trailing_pct": candidate.trailing_pct,
        "paper_trailing_activation_pct": candidate.activation_pct,
        "max_trades_per_day": min(config.max_trades_per_day, candidate.max_entries),
    })


def make_advanced(candidate, threshold=7, **instrument):
    if candidate.kind == "baseline":
        key = "trend_15_trailing" if candidate.id == "trend15_patient" else candidate.id
        return make_strategy(next(c for c in CANDIDATES if c.id == key), threshold, **instrument)
    return IntradayResearchStrategy(candidate, **instrument)


class IntradayResearchStrategy:
    def __init__(self, candidate, *, target_symbol="SOXL", context_symbols=DEFAULT_CONTEXT):
        self.c = candidate
        self.target_symbol, self.context_symbols = target_symbol, context_symbols
        self.day = None
        self.last_time = None
        self.last_holding = False
        self.entries = 0
        self.negative_count = 0

    def generate_signal(self, history, holding=False):
        bars = history.get(self.target_symbol, [])
        t = bars[-1].time if bars else ""
        indicators = {}

        def signal(action, reason):
            return Signal("multifactor", action, 10 if action == "BUY" else 0, [reason], indicators, t)

        if not bars:
            return signal("WAIT", "데이터 대기")
        now = timestamp(t)
        day = now.astimezone(NY).date()
        if day != self.day:
            self.day, self.entries, self.negative_count = day, 0, 0
            self.last_holding = False
        if holding and not self.last_holding:
            self.entries += 1
        if holding != self.last_holding:
            self.negative_count = 0
        self.last_holding = holding
        if self.last_time is not None and now <= self.last_time:
            return signal("WAIT", "완료 봉 중복 판단 방지")
        self.last_time = now
        market = session(now - timedelta(microseconds=1))
        if not market["open"]:
            return signal("WAIT", "정규장 대기")
        start = timestamp(market["start"])
        minute = int((now - start).total_seconds() / 60)
        if minute % 5:
            return signal("WAIT", "완료 5분봉 대기 · 보호 손절은 매분 검사")
        today = {}
        for symbol in (self.target_symbol, *self.context_symbols[:2]):
            xs = [b for b in history.get(symbol, []) if start < timestamp(b.time) <= now]
            # Require complete session-to-date bars. Never fabricate an opening
            # range/VWAP when the feed starts late or has holes.
            if len(xs) != minute or any(timestamp(b.time) != start + timedelta(minutes=i + 1)
                                        for i, b in enumerate(xs)):
                self.negative_count = 0
                return signal("WAIT", "당일 시가부터 연속된 동시각 데이터 대기")
            volume = sum(b.volume for b in xs)
            if volume <= 0:
                return signal("WAIT", "거래량 대기")
            slow = aggregate(xs, 5)
            closes = [b.close for b in slow]
            today[symbol] = {
                "bars": xs, "slow": slow, "price": xs[-1].close, "open": xs[0].open,
                "vwap": sum((b.high + b.low + b.close) / 3 * b.volume for b in xs) / volume,
                "fast": ema(closes, 3), "long": ema(closes, 8),
            }
        x = today[self.target_symbol]
        price, vwap = x["price"], x["vwap"]
        c = self.c
        context = all(today[s]["price"] > today[s]["vwap"] and today[s]["fast"] > today[s]["long"]
                      for s in self.context_symbols[:2])
        above = price > vwap * (1 + c.buffer_pct)
        trend = x["fast"] > x["long"] and price > x["long"]
        indicators.update(price=price, vwap=vwap, vwap_distance=(price / vwap - 1) * 100,
                          context_complete=True, regime="BULL_TREND" if trend and above else "SIDEWAYS",
                          research_candidate=c.id, minute_from_open=minute,
                          target_symbol=self.target_symbol, context_symbols=list(self.context_symbols[:2]))
        buy = False
        negative = price < vwap * (1 - c.buffer_pct)
        if c.kind in ("early", "pullback"):
            if len(x["slow"]) < 9:
                return signal("WAIT", "완료 5분봉 9개 대기")
            buy = above and trend and context
            negative = price < x["long"] * (1 - c.buffer_pct)
            if c.kind == "pullback":
                prior = [b.close for b in x["slow"][:-1]]
                buy = buy and prior[-1] <= ema(prior, 3) and price > x["fast"]
        elif c.kind == "orb":
            if minute <= c.opening_minutes or minute > 120:
                buy = False
            else:
                opening = x["bars"][:c.opening_minutes]
                buy = (opening[-1].close > opening[0].open
                       and price > max(b.high for b in opening) * (1 + c.buffer_pct)
                       and above and context)
        elif c.kind == "channel":
            buy = (minute >= 25 and above and context
                   and price > max(b.high for b in x["bars"][-21:-1]) * (1 + c.buffer_pct))
            negative = minute >= 15 and price < min(b.low for b in x["bars"][-11:-1])
        elif c.kind == "reclaim":
            if minute >= 30:
                prior = x["bars"][:-5]
                vol = sum(b.volume for b in prior)
                prior_vwap = sum((b.high + b.low + b.close) / 3 * b.volume for b in prior) / vol if vol else 0
                # 0.6% room to the observed high is a price-distance filter,
                # NOT an expected-return forecast.
                room = max(b.high for b in prior) / price - 1
                buy = prior[-1].close <= prior_vwap and above and context and room >= 0.006
        elif c.kind == "closing":
            remaining = (timestamp(market["end"]) - now).total_seconds() / 60
            buy = (remaining == 30 and minute >= 30 and above and context
                   and all(y["bars"][29].close > y["open"] for y in today.values()))
            negative = False
        elif c.kind == "opening":
            buy = minute == 30 and above and context and all(y["price"] > y["open"] for y in today.values())
        self.negative_count = self.negative_count + 1 if negative else 0
        if holding and self.negative_count >= c.confirmations:
            return signal("SELL", "연속된 완료 봉에서 추세 이탈 확인")
        if buy and not holding and self.entries < c.max_entries and (minute <= 330 or c.kind == "closing"):
            return signal("BUY", c.label + " 진입 조건 충족")
        return signal("WAIT", "추세 유지 또는 진입 조건 대기")
