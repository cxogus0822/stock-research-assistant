"""Offline, overnight research. No broker or operational portfolio dependency.

V4 rules checked against author posts 79263, 79264 and 85652 on 2026-09-22.
Execution remains an approximation: regular-session bars are not auction data.
"""

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from backend.app.domain import timestamp
from backend.app.market import NY, calendar, regular_bar, session

SOURCES = [
    {"title": "라오어 V4.0 일반모드", "url": "https://cafe.naver.com/infinitebuying/79263"},
    {"title": "라오어 V4.0 리버스모드", "url": "https://cafe.naver.com/infinitebuying/79264"},
    {"title": "2026-08-02 소진 기준 추가", "url": "https://cafe.naver.com/infinitebuying/85652"},
    {"title": "VR 공식 개요", "url": "https://cafe.naver.com/infinitebuying/38944"},
    {"title": "VR 실력공식 소개", "url": "https://cafe.naver.com/infinitebuying/41908"},
    {"title": "VR 실력공식 원본 영상", "url": "https://www.youtube.com/watch?v=cIp8G3AVtnM"},
    {"title": "2026년 VR 7기 안내", "url": "https://cafe.naver.com/infinitebuying/85947"},
]


def cents(x):
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def complete_days(bars, symbol):
    grouped = defaultdict(list)
    for b in bars:
        if b.symbol == symbol and regular_bar(b):
            b.validate()
            grouped[timestamp(b.time).astimezone(NY).date().isoformat()].append(b)
    if not grouped:
        raise ValueError(f"{symbol}_DATA_REQUIRED")
    out = []
    for day, xs in sorted(grouped.items()):
        xs.sort(key=lambda b: b.time)
        market = session(timestamp(xs[0].time) - timedelta(microseconds=1))
        start, end = timestamp(market["start"]), timestamp(market["end"])
        n = int((end - start).total_seconds() / 60)
        if len(xs) != n or any(timestamp(b.time) != start + timedelta(minutes=i + 1)
                               for i, b in enumerate(xs)):
            raise ValueError(f"INCOMPLETE_REGULAR_SESSION:{symbol}:{day}")
        out.append((day, xs))
    expected = [str(d.date()) for d in calendar().sessions_in_range(out[0][0], out[-1][0])]
    if [d for d, _ in out] != expected:
        raise ValueError(f"MISSING_TRADING_DAY:{symbol}")
    return out


@dataclass
class Order:
    side: str
    quantity: int
    kind: str
    limit: float | None
    reason: str


class Ledger:
    def __init__(self, config, symbol):
        if config.data_source != "demo" or symbol not in ("SOXL", "TQQQ"):
            raise ValueError("OVERNIGHT_OFFLINE_ONLY")
        self.c, self.symbol = config, symbol
        self.cash, self.quantity, self.basis = config.initial_capital, 0, 0.0
        self.realized, self.fees, self.fills = 0.0, 0.0, []

    @property
    def average(self):
        return self.basis / self.quantity if self.quantity else 0

    def costs(self, side, quantity, price):
        c = self.c
        return quantity * price * (c.buy_commission if side == "BUY" else c.sell_commission + c.sec_fee) + (
            min(c.other_fees_cap, quantity * c.other_fees_per_share) if side == "SELL" else 0)

    def price(self, side, reference):
        friction = (self.c.spread_bps / 2 + self.c.slippage_bps) / 10000
        return reference * (1 + friction if side == "BUY" else 1 - friction)

    def fill(self, order, reference, time, volume, planned_at):
        px = self.price(order.side, reference)
        if order.limit is not None and ((order.side == "BUY" and px > order.limit) or
                                       (order.side == "SELL" and px < order.limit)):
            return 0
        q = min(order.quantity, int(volume * self.c.participation_rate))
        if order.side == "BUY":
            q = min(q, int(self.cash / (px * (1 + self.c.buy_commission))))
        else:
            q = min(q, self.quantity)
        if q <= 0:
            return 0
        fee = self.costs(order.side, q, px)
        if order.side == "BUY":
            self.cash -= q * px + fee
            self.basis += q * px
            self.quantity += q
            self.realized -= fee
        else:
            cost = self.average * q
            self.realized += q * px - cost - fee
            self.cash += q * px - fee
            self.basis -= cost
            self.quantity -= q
            if not self.quantity:
                self.basis = 0
        self.fees += fee
        self.fills.append({"symbol": self.symbol, "side": order.side, "quantity": q, "price": px,
                           "fees": fee, "time": time, "planned_at": planned_at, "kind": order.kind,
                           "limit": order.limit, "reason": order.reason, "cash": self.cash})
        assert self.cash >= -1e-8 and self.quantity >= 0
        return q


def buy_ladder(budget, caps, commission):
    """Pre-session integer orders; lower tiers approximate the author's tables.

    Fee reserve, floor to cents and at most 100 extra levels are explicit local
    execution choices, not a claim to reproduce any proprietary calculator.
    """
    budget /= 1 + commission
    base = [(cap, int(budget * fraction / cap)) for cap, fraction in caps if cap > 0]
    orders = [Order("BUY", q, "LOC", cap, "분할 매수") for cap, q in base if q]
    count = sum(q for _, q in base)
    ceiling = min((p for p, _ in base), default=0)
    for k in range(1, 101):
        price = math.floor((budget / (count + k)) * 100 + 1e-8) / 100
        if price <= 0:
            break
        if price < ceiling:
            orders.append(Order("BUY", 1, "LOC", price, "하단 분할 매수"))
    return orders


class InfiniteV4:
    def __init__(self, n):
        if n not in (20, 40):
            raise ValueError("SUPPORTED_SPLITS_20_40_ONLY")
        self.n, self.turn, self.mode = n, 0.0, "NORMAL"
        self.first_reverse = False
        self.plan_mode = "NORMAL"
        self.normal_caps = []
        self.block = None

    def plan(self, ledger, closes, day):
        self.block = None
        if not ledger.quantity:
            self.turn, self.mode = 0.0, "NORMAL"
        elif self.mode == "NORMAL" and self.turn > self.n - 1:
            self.mode, self.first_reverse = "REVERSE", True
        self.plan_mode = self.mode
        if self.mode == "REVERSE":
            if len(closes) < 5:
                self.block = "리버스 기준에 필요한 이전 5거래일 부족"
                return []
            star = cents(sum(closes[-5:]) / 5)
            budget = ledger.cash / 4
            q = ledger.quantity // (self.n // 2)
            exhausted = budget < star * (1 + ledger.c.buy_commission)
            if self.first_reverse or exhausted:
                if not q:
                    self.block = "리버스 분할 매도 수량이 1주 미만"
                return [Order("SELL", q, "MOC", None, "리버스 현금 확보")]
            return [Order("SELL", q, "LOC", star, "리버스 매도"),
                    *buy_ladder(budget, [(star - 0.01, 1)], ledger.c.buy_commission)]
        budget = ledger.cash / (self.n - self.turn)
        target = 0.15 if ledger.symbol == "TQQQ" else 0.20
        if not ledger.quantity:
            cap = cents(closes[-1] * 1.10)
            self.normal_caps = [(cap, 1)]
            if budget < closes[-1] * (1 + ledger.c.buy_commission):
                self.block = "회당 매수 예산이 이전 종가 기준 1주 가격보다 작음"
            return buy_ladder(budget, self.normal_caps, ledger.c.buy_commission)
        star = cents(ledger.average * (1 + target * (1 - 2 * self.turn / self.n)))
        self.normal_caps = ([(star - 0.01, 0.5), (cents(ledger.average), 0.5)]
                            if self.turn < self.n / 2 else [(star - 0.01, 1)])
        quarter = ledger.quantity // 4
        return [Order("SELL", quarter, "LOC", star, "쿼터 매도"),
                Order("SELL", ledger.quantity - quarter, "LIMIT", cents(ledger.average * (1 + target)), "목표 지정가 매도"),
                *buy_ladder(budget, self.normal_caps, ledger.c.buy_commission)]

    def finish(self, ledger, fills, close):
        bought = any(f["side"] == "BUY" for f in fills)
        if self.plan_mode == "REVERSE":
            if any(f["side"] == "SELL" for f in fills):
                self.turn *= 1 - 2 / self.n
            if bought:
                self.turn += (self.n - self.turn) / 4
            self.first_reverse = False
            recovery = 0.85 if ledger.symbol == "TQQQ" else 0.80
            if ledger.quantity and close > ledger.average * recovery:
                self.mode = "NORMAL"  # Known only after this close: effective next session.
        else:
            if any(f["reason"] == "목표 지정가 매도" for f in fills):
                self.turn *= 0.25
            if any(f["reason"] == "쿼터 매도" for f in fills):
                self.turn *= 0.75
            if bought:
                # A fully executable leg advances its scheduled fraction, not
                # actual dollars / budget (integer leftovers must not bias T).
                px = ledger.price("BUY", close)
                self.turn += sum(fraction for cap, fraction in self.normal_caps if px <= cap)
        if not ledger.quantity:
            self.turn, self.mode = 0.0, "NORMAL"


class ValueRebalancing:
    def __init__(self, advanced=True, allocation=0.9, g=10, band=0.15, pool_fraction=0.5):
        self.advanced, self.allocation, self.g = advanced, allocation, g
        self.band, self.pool_fraction = band, pool_fraction
        self.value, self.anchor, self.cycle, self.remaining = 0.0, None, -1, 0.0
        self.initializing = False
        self.block = None

    def plan(self, ledger, closes, day):
        from datetime import date

        today = date.fromisoformat(day)
        if self.anchor is None:
            self.initializing = True
            self.anchor = today
            self.value = ledger.c.initial_capital * self.allocation
            self.remaining = self.value
            self.cycle = 0
            return buy_ladder(self.remaining, [(cents(closes[-1] * 1.1), 1)], ledger.c.buy_commission)
        cycle = (today - self.anchor).days // 14
        if cycle > self.cycle:
            actual = ledger.quantity * closes[-1]
            self.value += ledger.cash / self.g + ((actual - self.value) / (2 * math.sqrt(self.g)) if self.advanced else 0)
            self.cycle = cycle
            self.remaining = ledger.cash * self.pool_fraction
        if not ledger.quantity:
            self.block = "VR 보유 수량 부족 · 초기 설정 확인 필요"
            return []
        lower, upper = self.value * (1 - self.band), self.value * (1 + self.band)
        orders = []
        # Limits restore just inside the band, not all the way to V.
        for q in range(1, min(1000, ledger.quantity) + 1):
            cap = math.ceil(upper / (ledger.quantity - q + 1) * 100 - 1e-8) / 100
            orders.append(Order("SELL", 1, "LIMIT", cap, "VR 상단 조정"))
        budget = min(ledger.cash, self.remaining)
        committed = 0.0
        for q in range(1, 1001):
            cap = math.floor(lower / (ledger.quantity + q - 1) * 100 + 1e-8) / 100
            cost = cap * (1 + ledger.c.buy_commission)
            if cap <= 0 or committed + cost > budget + 1e-8:
                break
            committed += cost
            orders.append(Order("BUY", 1, "LIMIT", cap, "VR 하단 조정"))
        return orders

    def finish(self, ledger, fills, close):
        self.remaining -= sum(f["price"] * f["quantity"] + f["fees"] for f in fills if f["side"] == "BUY")
        # Initial allocation has its own budget. Pool allowance starts afterward.
        if self.initializing:
            self.initializing = False
            self.remaining = ledger.cash * self.pool_fraction


class Hold:
    """Same initial auction and allocation as VR, then no discretionary trades."""

    def __init__(self, allocation=0.9):
        self.allocation, self.started, self.block = allocation, False, None

    def plan(self, ledger, closes, day):
        if self.started:
            return []
        self.started = True
        return buy_ladder(ledger.cash * self.allocation, [(cents(closes[-1] * 1.1), 1)], ledger.c.buy_commission)

    def finish(self, ledger, fills, close):
        pass


def simulate(days, config, symbol, strategy):
    if len(days) < 2:
        raise ValueError("WARMUP_AND_TRADING_DAY_REQUIRED")
    ledger = Ledger(config, symbol)
    curve, states, closes = [], [], []
    # First complete day supplies pre-session information. No fabricated prior close.
    for day, bars in days:
        first_fill = len(ledger.fills)
        orders = strategy.plan(ledger, closes, day) if closes else []
        planned_at = states[-1]["time"] if states else None
        remaining = {i: o.quantity for i, o in enumerate(orders)}
        for bi, bar in enumerate(bars):
            volume_left = bar.volume
            for i, order in enumerate(orders):
                if not remaining[i] or (order.kind in ("LOC", "MOC") and bi != len(bars) - 1):
                    continue
                # Resting limits require strict trade-through. No high/low path
                # assumptions: use each completed minute's close as reference.
                if order.kind == "LIMIT" and ((order.side == "BUY" and bar.close >= order.limit) or
                                               (order.side == "SELL" and bar.close <= order.limit)):
                    continue
                request = Order(order.side, remaining[i], order.kind, order.limit, order.reason)
                q = ledger.fill(request, bar.close, bar.time, volume_left, planned_at)
                remaining[i] -= q
                volume_left -= q / config.participation_rate
            eq = ledger.cash + ledger.quantity * bar.close
            curve.append({"time": bar.time, "equity": eq, "price": bar.close,
                          "cash": ledger.cash, "quantity": ledger.quantity})
        if closes:
            # Do not silently turn partial auction fills into full T increments.
            auction = [o for o in orders if o.kind in ("LOC", "MOC") and o.quantity > 0]
            for side in ("BUY", "SELL"):
                expected = sum(o.quantity for o in auction if o.side == side and
                               (o.limit is None or (ledger.price(side, bars[-1].close) <= o.limit if side == "BUY"
                                else ledger.price(side, bars[-1].close) >= o.limit)))
                actual = sum(f["quantity"] for f in ledger.fills[first_fill:] if f["side"] == side and f["kind"] in ("LOC", "MOC"))
                if 0 < actual < expected:
                    raise ValueError("PARTIAL_AUCTION_FILL_NOT_SUPPORTED")
            strategy.finish(ledger, ledger.fills[first_fill:], bars[-1].close)
        closes.append(bars[-1].close)
        states.append({"time": bars[-1].time, "date": day, "cash": ledger.cash, "quantity": ledger.quantity,
                       "average": ledger.average, "equity": curve[-1]["equity"],
                       "turn": getattr(strategy, "turn", None), "mode": getattr(strategy, "mode", type(strategy).__name__),
                       "value": getattr(strategy, "value", None), "block": strategy.block})
    peak, drawdown = config.initial_capital, 0.0
    for point in curve:
        peak = max(peak, point["equity"])
        drawdown = min(drawdown, (point["equity"] / peak - 1) * 100)
    end = curve[-1]["equity"]
    unrealized = ledger.quantity * closes[-1] - ledger.basis
    assert abs(end - config.initial_capital - ledger.realized - unrealized) < 1e-6
    liquidation = ledger.quantity * ledger.price("SELL", closes[-1])
    liquidation_fee = ledger.costs("SELL", ledger.quantity, ledger.price("SELL", closes[-1]))
    return {"symbol": symbol, "fills": ledger.fills, "states": states, "curve": curve,
            "net_pnl": end - config.initial_capital, "return_pct": (end / config.initial_capital - 1) * 100,
            "realized_pnl": ledger.realized, "unrealized_pnl": unrealized,
            "liquidation_net_pnl": ledger.cash + liquidation - liquidation_fee - config.initial_capital,
            "fees": ledger.fees, "max_drawdown_pct": drawdown, "open_quantity": ledger.quantity,
            "fill_count": len(ledger.fills), "buy_days": len({f["time"][:10] for f in ledger.fills if f["side"] == "BUY"}),
            "sell_days": len({f["time"][:10] for f in ledger.fills if f["side"] == "SELL"}),
            "max_exposure_pct": max(p["quantity"] * p["price"] / p["equity"] * 100 for p in curve),
            "capital_usd": config.initial_capital}
