"""Causal, offline cash-first trend study. Never registered with a broker engine."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from math import floor

from backend.app.domain import Bar, iso, timestamp
from backend.app.execution import ExecutionModel
from backend.app.market import NY, calendar
from backend.app.strategies import ema

SYMBOLS = ("SOXL", "QQQ", "SMH")


@dataclass(frozen=True)
class Candidate:
    id: str
    label: str
    entry: str
    daily_filter: bool = False


CANDIDATES = (
    Candidate("breakout", "15분 돌파 · 60분 동반 상승", "breakout"),
    Candidate("pullback", "15분 눌림목 회복 · 60분 동반 상승", "pullback"),
    Candidate("daily_breakout", "일봉 상승까지 확인 · 15분 돌파", "breakout", True),
)
RULES = dict(position_cap=.20, risk_per_trade=.005, daily_loss_limit=.005,
             account_drawdown_limit=.02, max_entries=2, cooldown_minutes=60,
             stop_atr=2., min_stop_pct=.01, max_stop_pct=.04, trail_atr=2.5,
             trail_activation_r=1., efficiency_min=.30, entry_start_minute=60,
             entry_end_minute=300, exit_confirmations=2, overnight=False)
GATE = dict(min_trades=5, min_profit_factor=1.2, max_drawdown_pct=2.,
            profitable_after_stress=True, nonnegative_without_best_day=True)


def read_yahoo(raw, symbol, interval=5):
    r = raw["chart"]["result"][0]
    if r["meta"]["symbol"] != symbol:
        raise ValueError("SYMBOL_MISMATCH")
    q = r["indicators"]["quote"][0]
    bars = []
    for i, t in enumerate(r["timestamp"]):
        start = datetime.fromtimestamp(t, timezone.utc)
        day = start.astimezone(NY).date().isoformat()
        cal = calendar()
        if not cal.is_session(day):
            continue
        opening, closing = cal.session_open(day).to_pydatetime(), cal.session_close(day).to_pydatetime()
        if not opening <= start < closing:
            continue  # Provider's 16:00 marker is not an extra regular bar.
        values = [q[k][i] for k in ("open", "high", "low", "close", "volume")]
        if any(v is None for v in values):
            raise ValueError(f"MISSING_BAR:{symbol}:{start}")
        b = Bar(symbol, iso(start + timedelta(minutes=interval)), *map(float, values), "yahoo_5m")
        b.validate()
        bars.append(b)
    return bars


def daily_from_yahoo(raw):
    r = raw["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    return [(datetime.fromtimestamp(t, timezone.utc).astimezone(NY).date().isoformat(), float(q["close"][i]))
            for i, t in enumerate(r["timestamp"]) if q["close"][i] is not None]


def validate_aligned(bars, interval):
    groups = defaultdict(lambda: defaultdict(list))
    for b in bars:
        if b.symbol in SYMBOLS:
            b.validate()
            groups[timestamp(b.time).astimezone(NY).date().isoformat()][b.symbol].append(b)
    dates = sorted(groups)
    expected_days = [str(d.date()) for d in calendar().sessions_in_range(dates[0], dates[-1])]
    if dates != expected_days:
        raise ValueError("MISSING_SESSION")
    for day in dates:
        start, end = calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
        count = int((end - start).total_seconds() / (interval * 60))
        expected = [iso(start + timedelta(minutes=interval * (i + 1))) for i in range(count)]
        for symbol in SYMBOLS:
            xs = sorted(groups[day][symbol], key=lambda b: b.time)
            if [iso(timestamp(b.time)) for b in xs] != expected:
                raise ValueError(f"INCOMPLETE_SESSION:{symbol}:{day}")
            groups[day][symbol] = xs
    return dates, groups


def fold(xs):
    return dict(open=xs[0].open, high=max(b.high for b in xs), low=min(b.low for b in xs),
                close=xs[-1].close, volume=sum(b.volume for b in xs))


def frame_features(xs):
    if len(xs) < 24:
        return None
    closes = [x["close"] for x in xs]
    tr = [max(b["high"]-b["low"], abs(b["high"]-a["close"]), abs(b["low"]-a["close"]))
          for a, b in zip(xs, xs[1:])]
    atr = sum(tr[:14]) / 14
    for x in tr[14:]:
        atr = (13*atr + x) / 14
    travel = sum(abs(b-a) for a, b in zip(closes[-15:], closes[-14:]))
    return dict(price=closes[-1], fast=ema(closes, 8), slow=ema(closes, 21),
                slow_prior=ema(closes[:-3], 21), atr=atr,
                efficiency=abs(closes[-1]-closes[-15])/travel if travel else 0,
                prior_high=max(x["high"] for x in xs[-5:-1]),
                pullback=xs[-2]["low"] <= ema(closes[:-1], 8) and closes[-1] > xs[-2]["high"])


def prepare(bars, interval, daily, *, seed=None, return_state=False):
    dates, grouped = validate_aligned(bars, interval)
    frames = deepcopy(seed) if seed is not None else {n: {s: [] for s in SYMBOLS} for n in (15, 60)}
    features = {n: {s: frame_features(frames[n][s]) for s in SYMBOLS} for n in (15, 60)}
    rows = []
    for day in dates:
        xs = grouped[day]
        day_filter = {}
        for s in SYMBOLS:
            past = [px for d, px in daily[s] if d < day]
            day_filter[s] = len(past) >= 60 and past[-1] > ema(past, 20) > ema(past, 50)
        for i, bar in enumerate(xs["SOXL"]):
            minute = (i+1)*interval
            for n in (15, 60):
                if minute % n == 0:
                    for s in SYMBOLS:
                        frames[n][s].append(fold(xs[s][i+1-n//interval:i+1]))
                        features[n][s] = frame_features(frames[n][s])
            rows.append(dict(bar=bar, day=day, minute=minute, total_minutes=len(xs["SOXL"])*interval,
                             interval=interval, m15=features[15].copy(), m60=features[60].copy(),
                             daily_ok=all(day_filter.values()),
                             day_move=bar.close/xs["SOXL"][0].open-1))
    return (rows, frames) if return_state else rows


def admission(row, candidate, cost_ratio):
    a, h = row["m15"]["SOXL"], row["m60"]
    if not a or any(h[s] is None for s in SYMBOLS):
        return "warmup", None
    if not 60 <= row["minute"] <= min(300, row["total_minutes"] - 60):
        return "entry_time", None
    if row["day_move"] <= -.03:
        return "day_drop", None
    if not all(h[s]["price"] > h[s]["fast"] > h[s]["slow"]
               and h[s]["slow"] > h[s]["slow_prior"] for s in SYMBOLS):
        return "hourly_trend", None
    if candidate.daily_filter and not row["daily_ok"]:
        return "daily_trend", None
    if not (a["price"] > a["fast"] > a["slow"] and a["slow"] > a["slow_prior"]):
        return "minute_trend", None
    if a["efficiency"] < .30:
        return "choppy", None
    distance = max(a["atr"] * 2, a["price"] * .01)
    if distance / a["price"] > .04:
        return "excess_volatility", None
    if 3*a["atr"]/a["price"] < 3*cost_ratio:
        return "cost_margin", None
    trigger = a["price"] > a["prior_high"] * 1.001 if candidate.entry == "breakout" else a["pullback"]
    if not trigger:
        return "entry_pattern", None
    return "eligible", distance


def simulate(rows, config, candidate=None, *, hold=False, admission_fn=None, max_hold_minutes=None):
    if config.data_source != "demo" or not config.dry_run:
        raise ValueError("OFFLINE_ONLY")
    model = ExecutionModel(config)
    cash, qty, average, entry_fee, stop_distance = config.initial_capital, 0, 0., 0., 0.
    pending, day, last_exit, entry_time = None, None, None, None
    peak, top, day_start = 0., config.initial_capital, config.initial_capital
    day_halted, halted = False, False
    entries, negative, exposure_minutes = 0, 0, 0
    fills, trades, curve, logs = [], [], [], []
    blocks = Counter()
    gross_cost_ratio = config.buy_commission + config.sell_commission + config.sec_fee + (config.spread_bps + 2*config.slippage_bps)/10000
    for index, row in enumerate(rows):
        b = row["bar"]
        now = timestamp(b.time)
        if row["day"] != day:
            day = row["day"]
            pending, day_halted, entries, negative = None, False, 0, 0
            day_start = cash + qty*b.open
        if hold and index == 0:
            pending = dict(side="BUY", q=floor(cash*.20/b.open), reason="hold", decision_at=None, distance=0.)
        if pending:
            side, q = pending["side"], pending["q"]
            if side == "BUY":
                unit = model.fill("BUY", 1, b.open, b.volume)
                if unit:
                    q = min(q, floor(cash/(unit.price+unit.fees)), floor((cash+qty*b.open)*.20/unit.price))
                    if not hold:
                        q = min(q, floor((cash+qty*b.open)*.005/pending["distance"]))
                        if day_halted or halted:
                            q = 0
                else:
                    q = 0
            else:
                q = min(q, qty)
            f = model.fill(side, q, b.open, b.volume)
            if f:
                if side == "BUY":
                    qty, average, entry_fee = f.quantity, f.price, f.fees
                    stop_distance, peak, entry_time = pending["distance"], f.price, b.time
                    cash -= qty*average + f.fees
                    entries += 1
                else:
                    allocated = entry_fee * f.quantity/qty
                    pnl = f.quantity*(f.price-average)-allocated-f.fees
                    cash += f.quantity*f.price-f.fees
                    trades.append(dict(entry_time=entry_time, exit_time=b.time, net_pnl=pnl,
                                       reason=pending["reason"], quantity=f.quantity))
                    qty -= f.quantity
                    entry_fee -= allocated
                    if not qty:
                        last_exit, negative = now, 0
                fills.append(dict(time=b.time, side=side, quantity=f.quantity, price=f.price, fees=f.fees,
                                  reason=pending["reason"], decision_at=pending["decision_at"],
                                  planned_risk=f.quantity*stop_distance if side == "BUY" and not hold else None))
            pending = None
        eq = cash+qty*b.close
        top = max(top, eq)
        halted |= eq < top*(1-.02)
        day_halted |= eq < day_start*(1-.005)
        exposure_minutes += row["interval"] if qty else 0
        curve.append(dict(time=b.time, equity=eq, quantity=qty, price=b.close))
        assert cash >= -1e-8 and qty >= 0
        if hold or candidate is None:
            continue
        a = row["m15"]["SOXL"]
        if qty:
            peak = max(peak, b.close)
            stop = average-stop_distance
            if peak >= average+stop_distance and a:
                stop = max(stop, peak-2.5*a["atr"])
            if row["minute"] % 15 == 0 and a:
                negative = negative+1 if b.close < a["slow"] else 0
            reason = ("account_guard" if halted else "daily_guard" if day_halted else
                      "volatility_stop" if b.close <= stop else "trend_exit" if negative >= 2 else
                      "time_exit" if max_hold_minutes is not None and
                      (now-timestamp(entry_time)).total_seconds()/60+row["interval"] >= max_hold_minutes else
                      "session_exit" if row["minute"] >= row["total_minutes"]-row["interval"] else None)
            if reason:
                pending = dict(side="SELL", q=qty, reason=reason, decision_at=b.time)
        elif row["minute"] % 15 == 0:
            if halted or day_halted:
                reason, distance = "loss_guard", None
            elif entries >= 2:
                reason, distance = "entry_limit", None
            elif last_exit and (now-last_exit).total_seconds() < 3600:
                reason, distance = "cooldown", None
            else:
                reason, distance = (admission_fn or admission)(row, candidate, gross_cost_ratio)
            if reason == "eligible":
                q = min(floor(eq*.20/b.close), floor(eq*.005/distance), floor(cash/(b.close*(1+gross_cost_ratio))))
                if q:
                    pending = dict(side="BUY", q=q, reason=candidate.id, decision_at=b.time, distance=distance)
                else:
                    reason = "share_budget"
            blocks[reason] += 1
            logs.append(dict(time=b.time, reason=reason))
    final = curve[-1]["equity"]
    high, dd = config.initial_capital, 0.
    daily_equity = {}
    for point in curve:
        high = max(high, point["equity"])
        dd = min(dd, (point["equity"]/high-1)*100)
        daily_equity[timestamp(point["time"]).astimezone(NY).date().isoformat()] = point["equity"]
    profits = []
    prior = config.initial_capital
    for value in daily_equity.values():
        profits.append(value-prior)
        prior = value
    wins = sum(t["net_pnl"] for t in trades if t["net_pnl"] > 0)
    losses = -sum(t["net_pnl"] for t in trades if t["net_pnl"] < 0)
    unrealized = qty*(curve[-1]["price"]-average)-entry_fee if qty else 0.
    assert abs(final-config.initial_capital-sum(t["net_pnl"] for t in trades)-unrealized) < 1e-7
    return dict(net_pnl=final-config.initial_capital, return_pct=(final/config.initial_capital-1)*100,
                max_drawdown_pct=dd, trade_count=len(trades), buy_count=sum(f["side"]=="BUY" for f in fills),
                fees=sum(f["fees"] for f in fills), profit_factor=wins/losses if losses else None,
                gross_win_pnl=wins, gross_loss_pnl=losses,
                worst_day_pct=min(profits)/config.initial_capital*100,
                pnl_without_best_day=final-config.initial_capital-max(profits),
                cash_time_pct=100*(1-exposure_minutes/sum(r["interval"] for r in rows)),
                open_quantity=qty, halted=halted if candidate is not None else False,
                guard_applied=candidate is not None, blocks=dict(blocks), daily_equity=daily_equity,
                fills=fills, trades=trades, curve=curve, decisions=logs)


def rejection(result, stress):
    reasons = []
    if result["trade_count"] < 5:
        reasons.append("거래 표본 5회 미만")
    if result["net_pnl"] <= 0:
        reasons.append("비용 차감 후 비수익")
    if result["profit_factor"] is not None and result["profit_factor"] < 1.2:
        reasons.append("총이익/총손실 1.2 미만")
    if result["max_drawdown_pct"] < -2:
        reasons.append("최대 낙폭 2% 초과")
    if result["pnl_without_best_day"] < 0:
        reasons.append("최고 수익 하루 제외 시 손실")
    if stress["net_pnl"] <= 0:
        reasons.append("비용 스트레스 후 비수익")
    return reasons


def select(train, stress):
    eligible = [key for key, value in train.items() if not rejection(value, stress[key])]
    return sorted(eligible, key=lambda key: (-train[key]["net_pnl"], key))[0] if eligible else "cash"


def manifest():
    return dict(candidates=[asdict(c) for c in CANDIDATES], rules=RULES, gate=GATE)
