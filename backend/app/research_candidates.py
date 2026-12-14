"""Fixed, small research universe. Never registered as live strategies."""

from dataclasses import asdict, dataclass

from backend.app.domain import timestamp
from backend.app.market import NY, aggregate
from backend.app.strategies import DEFAULT_CONTEXT, RuleStrategy, Signal, ema


@dataclass(frozen=True)
class Candidate:
    id: str
    label: str
    kind: str = "corrected"
    interval: int = 1
    confirmations: int = 1
    buffer_pct: float = 0
    cooldown: int = 0
    exit_policy: str = "fixed"


CANDIDATES = (
    Candidate("legacy", "수정 전 기존 전략", "legacy"),
    Candidate("corrected", "지표 계산 수정만"),
    *(
        Candidate(
            f"buffer_{n}_{policy}",
            f"{n}분마다 판단 · 매도 확인 · {('고정 익절' if policy == 'fixed' else '추적 청산')}",
            "buffer",
            n,
            3 if n == 1 else 2,
            0.1,
            10,
            policy,
        )
        for n in (1, 5, 15)
        for policy in ("fixed", "trailing")
    ),
    *(
        Candidate(
            f"trend_{n}_{policy}",
            f"완료 {n}분봉 추세 · {('고정 익절' if policy == 'fixed' else '추적 청산')}",
            "trend",
            n,
            2,
            0.1,
            10,
            policy,
        )
        for n in (5, 15)
        for policy in ("fixed", "trailing")
    ),
)


def manifest():
    return [asdict(x) for x in CANDIDATES]


class BufferedStrategy:
    def __init__(self, candidate, threshold=7, *, target_symbol="SOXL", context_symbols=DEFAULT_CONTEXT):
        self.candidate = candidate
        self.target_symbol, self.context_symbols = target_symbol, context_symbols
        self.base = RuleStrategy("multifactor", threshold, target_symbol=target_symbol, context_symbols=context_symbols)
        self.day = None
        self.last_time = None
        self.negative_count = 0
        self.last_holding = False

    def generate_signal(self, history, holding=False):
        raw = self.base.generate_signal(history, holding)
        now = timestamp(raw.timestamp)
        day = now.astimezone(NY).date()
        if day != self.day or holding != self.last_holding:
            self.negative_count = 0
            self.day = day
            self.last_holding = holding

        def signal(action, reason):
            return Signal(
                "multifactor", action, raw.signal_score, [reason] + raw.reason, raw.indicators, raw.timestamp
            )

        c = self.candidate
        if self.last_time == now:
            return signal("WAIT", "같은 완료 봉 중복 판단 방지")
        self.last_time = now
        if int(now.timestamp()) % (c.interval * 60):
            return signal("WAIT", "지정된 판단 간격 대기 · 보호 청산은 매분 검사")
        f = raw.indicators
        if not f or not f.get("context_complete"):
            self.negative_count = 0
            return signal("WAIT", "당일 연속 데이터 대기")
        buy = raw.signal == "BUY"
        negative = raw.signal == "SELL" and f["vwap_distance"] < -c.buffer_pct
        if c.kind == "trend":
            slow = {}
            for symbol in (self.target_symbol, *self.context_symbols[:2]):
                xs = [
                    b
                    for b in history.get(symbol, [])
                    if timestamp(b.time) <= now and timestamp(b.time).astimezone(NY).date() == day
                ]
                xs = [b for b in aggregate(xs, c.interval) if timestamp(b.time) <= now]
                if (
                    len(xs) < 13
                    or timestamp(xs[-1].time) != now
                    or any(
                        (timestamp(b.time) - timestamp(a.time)).total_seconds() != c.interval * 60
                        for a, b in zip(xs[-13:], xs[-12:])
                    )
                ):
                    self.negative_count = 0
                    return signal("WAIT", "완료된 상위 시간봉 13개 대기")
                closes = [b.close for b in xs]
                slow[symbol] = (ema(closes, 5), ema(closes, 13), closes[-1])
            fast, long, px = slow[self.target_symbol]
            buy = (
                not holding
                and fast > long
                and px > long
                and f["vwap_distance"] > c.buffer_pct
                and all(slow[s][0] > slow[s][1] for s in self.context_symbols[:2])
                and f["regime"] not in ("HIGH_VOLATILITY", "RISK_OFF")
            )
            negative = holding and fast < long and px < long * (1 - c.buffer_pct / 100)
        self.negative_count = self.negative_count + 1 if negative else 0
        if holding and self.negative_count >= c.confirmations:
            return signal("SELL", f"매도 완충 구간 이탈 {c.confirmations}회 연속 확인")
        if buy and not holding:
            return signal("BUY", "비교 후보 진입 조건 충족")
        return signal("WAIT", "보유 유지 또는 진입 대기")


def make_strategy(candidate, threshold=7, **instrument):
    if candidate.kind == "legacy":
        if instrument.get("target_symbol", "SOXL") != "SOXL":
            raise ValueError("LEGACY_SOXL_ONLY")
        from backend.app.research_legacy_strategy import RuleStrategy as Legacy

        return Legacy("multifactor", threshold)
    if candidate.kind == "corrected":
        return RuleStrategy("multifactor", threshold, **instrument)
    return BufferedStrategy(candidate, threshold, **instrument)
