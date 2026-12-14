"""Signal event study. Forward labels never enter decisions or features.

Outcomes are independent hypothetical one-share trades, not portfolio returns.
One event per pattern per 30 minutes is retained before comparing filters.
"""
from collections import defaultdict
from math import floor

import numpy as np

from backend.app.domain import timestamp
from backend.app.execution import ExecutionModel

HORIZONS = (5, 15, 30)
FILTERS = ("trend15", "trend60", "chop", "day_drop", "volatility", "cost", "budget")
PROFILES = {"raw": (), "trend15": ("trend15",), "trend15_60": ("trend15", "trend60"),
            "full": FILTERS,
            **{f"without_{name}": tuple(f for f in FILTERS if f != name) for name in FILTERS}}
SELECTABLE = ("full", "without_trend60", "without_chop")
GATE = dict(min_events=30, min_days=8, horizon=15, min_stress_mean_pct=0,
            min_without_best_day_pct=0, bootstrap_repetitions=2000,
            lower_tail=.05/6, candidates=6)


def flags(row, config):
    a, hourly = row["m15"]["SOXL"], row["m60"]
    if a is None:
        return {key:False for key in FILTERS}
    px = row["bar"].close
    distance = max(a["atr"]*2, px*.01)
    cost = config.buy_commission+config.sell_commission+config.sec_fee+(config.spread_bps+2*config.slippage_bps)/10000
    return dict(trend15=px > a["fast"] > a["slow"] and a["slow"] > a["slow_prior"],
                trend60=all(v and v["price"] > v["fast"] > v["slow"] and v["slow"] > v["slow_prior"] for v in hourly.values()),
                chop=a["efficiency"] >= .30, day_drop=row["day_move"] > -.03,
                volatility=distance/px <= .04, cost=3*a["atr"]/px >= 3*cost,
                budget=min(floor(config.initial_capital*.20/px), floor(config.initial_capital*.005/distance),
                           floor(config.initial_capital/(px*(1+cost)))) >= 1)


def signal_events(rows, config):
    """All inputs used here are available at signal time; independent of labels."""
    last = {}
    events = []
    for i,row in enumerate(rows):
        a = row["m15"]["SOXL"]
        if not a or row["minute"] % 15 or not 60 <= row["minute"] <= min(300, row["total_minutes"]-60):
            continue
        for pattern,hit in (("breakout", a["price"] > a["prior_high"]*1.001), ("pullback", a["pullback"])):
            if not hit:
                continue
            now = timestamp(row["bar"].time)
            if pattern in last and (now-last[pattern]).total_seconds() < 1800:
                continue
            last[pattern] = now
            events.append(dict(index=i, time=row["bar"].time, day=row["day"], pattern=pattern,
                               time_bucket="early" if row["minute"] <= 150 else "late",
                               flags=flags(row, config), stop_distance=max(2*a["atr"],row["bar"].close*.01)))
    return events


def label_event(event, rows, config):
    """Next-bar-open entry/exit, same-session complete horizons only.

    OHLC barrier order is censored when both levels touch the same bar; never
    treat that as a win. Barriers are path diagnostics, NOT assumed stop fills.
    """
    model = ExecutionModel(config)
    i = event["index"]
    step = rows[i]["interval"]
    if i+1 >= len(rows):
        return None
    entry_bar = rows[i+1]["bar"]
    buy = model.fill("BUY", 1, entry_bar.open, entry_bar.volume)
    if buy is None:
        return None
    out = {}
    for horizon in HORIZONS:
        exit_index = i+1+horizon//step
        if horizon % step or exit_index >= len(rows) or rows[exit_index]["day"] != event["day"]:
            return None
        exit_bar = rows[exit_index]["bar"]
        sell = model.fill("SELL", 1, exit_bar.open, exit_bar.volume)
        if sell is None:
            return None
        path = [r["bar"] for r in rows[i+1:exit_index]]
        if any((timestamp(b.time)-timestamp(a.time)).total_seconds() != step*60 for a,b in zip(path,path[1:])):
            raise ValueError("INCOMPLETE_FORWARD_PATH")
        low, high = buy.price-event["stop_distance"], buy.price+event["stop_distance"]
        first = "neither"
        for bar in path:
            down, up = bar.low <= low, bar.high >= high
            if down or up:
                first = "ambiguous" if down and up else "stop_first" if down else "target_first"
                break
        pnl = sell.price-buy.price-buy.fees-sell.fees
        out[str(horizon)] = dict(net_usd=pnl, net_pct=100*pnl/(buy.price+buy.fees),
                                 price_return_pct=100*(exit_bar.open/entry_bar.open-1),
                                 mfe_pct=max(0,100*(max(b.high for b in path)/buy.price-1)),
                                 mae_pct=min(0,100*(min(b.low for b in path)/buy.price-1)),
                                 first_barrier=first, entry_price=buy.price, exit_price=sell.price,
                                 fees=buy.fees+sell.fees, entry_bar_end=entry_bar.time,
                                 exit_bar_end=exit_bar.time)
    path_rows = rows[i+1:i+1+30//step]
    forward_path = [dict(time=r["bar"].time,minute=(j+1)*step,
                         close_pct=100*(r["bar"].close/buy.price-1),
                         high_pct=100*(r["bar"].high/buy.price-1),
                         low_pct=100*(r["bar"].low/buy.price-1)) for j,r in enumerate(path_rows)]
    return dict(event, outcomes=out,forward_path=forward_path,barrier_pct=100*event["stop_distance"]/buy.price)


def accepted(event, profile):
    return all(event["flags"][key] for key in PROFILES[profile])


def summary(events, horizon=15, *, bootstrap=False):
    xs = [e["outcomes"][str(horizon)] for e in events]
    n = len(xs)
    if not n:
        return dict(n=0, days=0, mean_net_pct=None, mean_price_return_pct=None, win_rate_pct=None, mean_mfe_pct=None,
                    mean_mae_pct=None, stop_first_lower_pct=None, stop_first_upper_pct=None,
                    ambiguous=0, neither=0, ci_low_pct=None, mean_without_best_day_pct=None,
                    hypothetical_pnl_usd=0)
    values = [x["net_pct"] for x in xs]
    grouped = defaultdict(list)
    for e in events:
        grouped[e["day"]].append(e["outcomes"][str(horizon)]["net_pct"])
    best = max(grouped,key=lambda day:sum(grouped[day]))
    rest = [v for day,vs in grouped.items() if day != best for v in vs]
    lower = None
    if bootstrap and len(grouped) >= 2:
        rng = np.random.default_rng(314159)
        sums = np.array([sum(v) for v in grouped.values()])
        counts = np.array([len(v) for v in grouped.values()])
        draws = rng.integers(0,len(sums),size=(GATE["bootstrap_repetitions"],len(sums)))
        means = sums[draws].sum(axis=1)/counts[draws].sum(axis=1)
        lower = float(np.quantile(means,GATE["lower_tail"]))
    stop = sum(x["first_barrier"] == "stop_first" for x in xs)
    ambiguous = sum(x["first_barrier"] == "ambiguous" for x in xs)
    return dict(n=n, days=len(grouped), mean_net_pct=float(np.mean(values)),
                mean_price_return_pct=float(np.mean([x["price_return_pct"] for x in xs])),
                win_rate_pct=100*sum(v>0 for v in values)/n,
                mean_mfe_pct=float(np.mean([x["mfe_pct"] for x in xs])),
                mean_mae_pct=float(np.mean([x["mae_pct"] for x in xs])),
                stop_first_lower_pct=100*stop/n, stop_first_upper_pct=100*(stop+ambiguous)/n,
                ambiguous=ambiguous, neither=sum(x["first_barrier"]=="neither" for x in xs),
                ci_low_pct=lower, mean_without_best_day_pct=float(np.mean(rest)) if rest else None,
                hypothetical_pnl_usd=sum(x["net_usd"] for x in xs))


def select(train, stressed):
    rows = []
    for pattern in ("breakout", "pullback"):
        for profile in SELECTABLE:
            xs = [e for e in train if e["pattern"] == pattern and accepted(e,profile)]
            identifiers = {(e["time"],e["pattern"]) for e in xs}
            stress_xs = [e for e in stressed if (e["time"],e["pattern"]) in identifiers]
            base, stress = summary(xs,bootstrap=True), summary(stress_xs)
            reasons = []
            if base["n"] < GATE["min_events"]: reasons.append("신호 표본 30회 미만")
            if base["days"] < GATE["min_days"]: reasons.append("신호 발생일 8일 미만")
            if base["ci_low_pct"] is None or base["ci_low_pct"] <= 0: reasons.append("날짜 묶음 재표본 하한이 양수 아님")
            if stress["mean_net_pct"] is None or stress["mean_net_pct"] <= 0: reasons.append("비용 증가 후 평균 이익 미확인")
            if base["mean_without_best_day_pct"] is None or base["mean_without_best_day_pct"] < 0: reasons.append("최고 수익 하루 제외 시 이익 미확인")
            rows.append(dict(pattern=pattern,profile=profile,summary=base,stress=stress,rejected=reasons))
    eligible = [r for r in rows if not r["rejected"]]
    chosen = max(eligible,key=lambda r:r["summary"]["mean_net_pct"]) if eligible else None
    return dict(selected=dict(pattern=chosen["pattern"],profile=chosen["profile"],horizon=15) if chosen else None,
                action="candidate" if chosen else "cash", candidates=rows)


def profile_admission(profile, config, allowed_times=None):
    """Causal adapter for the existing offline account replay; labels unavailable."""
    def decide(row,candidate,cost_ratio):
        if allowed_times is not None and row["bar"].time not in allowed_times:
            return "event_spacing",None
        a = row["m15"]["SOXL"]
        if a is None: return "warmup",None
        if not 60 <= row["minute"] <= min(300,row["total_minutes"]-60): return "entry_time",None
        f = flags(row,config)
        for key in PROFILES[profile]:
            if not f[key]: return key,None
        trigger = a["price"] > a["prior_high"]*1.001 if candidate.entry=="breakout" else a["pullback"]
        if not trigger: return "entry_pattern",None
        return "eligible",max(2*a["atr"],row["bar"].close*.01)
    return decide
