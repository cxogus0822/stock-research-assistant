"""Offline paper-only replay. This module never constructs a broker client."""

import hashlib
import json
from collections import defaultdict
from statistics import mean

from backend.app.backtest import metrics
from backend.app.directional import DirectionalModel
from backend.app.domain import Bar, timestamp
from backend.app.execution import ExecutionPolicy
from backend.app.market import regular_bar, session
from backend.app.microstructure import Microstructure
from backend.app.portfolio import PaperPortfolio
from backend.app.strategies import RuleStrategy


def execution_metrics(p, bars):
    groups = defaultdict(list)
    for o in p.s["orders"]:
        groups[o.get("root_id", o["id"])].append(o)
    roots = [xs[0] for xs in groups.values()]
    requested = sum(o["quantity"] for o in roots)
    filled = sum(f["quantity"] for f in p.s["fills"])
    completed = sum(sum(o["filled"] for o in xs) >= xs[0]["quantity"] for xs in groups.values())
    misses = sum(sum(o["filled"] for o in xs) == 0 for xs in groups.values())
    ticks = [b for b in bars if b.symbol == "SOXL"]
    opportunity = 0.0
    for xs in groups.values():
        o = xs[0]
        remaining = max(0, o["quantity"] - sum(x["filled"] for x in xs))
        forward = next(
            (b for b in ticks if 60 <= (timestamp(b.time) - timestamp(o["created"])).total_seconds() <= 120),
            None,
        )
        if forward:
            opportunity += (
                remaining * (forward.close - o["requested_price"]) * (1 if o["side"] == "BUY" else -1)
            )
    curve = p.s["equity_curve"]
    source = "synthetic" if bars and all(b.source == "synthetic" for b in bars) else "imported"
    performance = metrics(p.s["trades"], curve, p.c.initial_capital, source)
    fills = p.s["fills"]
    buys = [f for f in fills if f["side"] == "BUY"]
    buyq = sum(f["quantity"] for f in buys)
    return {
        "mode": p.s["execution_mode"],
        "order_intents": len(roots),
        "fill_rate_pct": filled / requested * 100 if requested else None,
        "full_fill_rate_pct": completed / len(roots) * 100 if roots else None,
        "miss_rate_pct": misses / len(roots) * 100 if roots else None,
        "average_entry_price": sum(f["price"] * f["quantity"] for f in buys) / buyq if buyq else None,
        "average_shortfall_bps": sum(f["shortfall_bps"] * f["quantity"] for f in fills) / filled
        if filled
        else None,
        "average_fill_delay_ms": mean(f["fill_delay_ms"] for f in fills) if fills else None,
        "spread_cost": sum(f["spread_cost"] for f in fills),
        "fees": p.s["fees"],
        "missed_opportunity_60s_usd": opportunity,
        "net_pnl": performance["net_pnl"],
        "expectancy": performance["expectancy"],
        "max_drawdown_pct": performance["max_drawdown_pct"],
        "average_holding_minutes": performance["average_holding_minutes"],
        "open_quantity": p.s["position"]["quantity"],
        "by_regime": [
            {
                "regime": regime,
                "net_pnl": sum(t["net_pnl"] for t in p.s["trades"] if t["market_regime"] == regime),
                "exits": sum(t["market_regime"] == regime for t in p.s["trades"]),
            }
            for regime in sorted({str(t["market_regime"]) for t in p.s["trades"]})
        ],
    }


def compare_execution(bars, config, strategy="directional", threshold=7):
    portfolios = [
        PaperPortfolio(config.model_copy(update={"data_source": "demo", "paper_execution_mode": mode}))
        for mode in ("MARKET", "LIMIT_PASSIVE", "LIMIT_AGGRESSIVE")
    ]
    for p in portfolios:
        p.s["strategy"] = strategy
    history = {s: [] for s in config.symbols}
    grouped = defaultdict(list)
    for b in bars:
        b.validate()
        if regular_bar(b):
            grouped[b.time].append(b)
    model, rule = DirectionalModel(config), RuleStrategy(strategy, threshold)
    tape = []
    for t, batch in sorted(grouped.items()):
        for b in batch:
            history[b.symbol] = (history[b.symbol] + [b])[-900:]
        b = next((x for x in batch if x.symbol == "SOXL"), None)
        if b is None:
            continue
        # Shared directional intentions, independent of each execution ledger.
        sig = (
            model.signal(model.evaluate(history, holding=True))
            if strategy == "directional"
            else rule.generate_signal(history, True)
        )
        tape.append(sig.dict())
        for p in portfolios:
            p.s["quotes"]["SOXL"] = {
                "bid": b.close * (1 - config.spread_bps / 20000),
                "ask": b.close * (1 + config.spread_bps / 20000),
            }
            p.s["last_tick"] = t
            p.on_bar(b, history, signal_override=sig)
    rows = [execution_metrics(p, bars) for p in portfolios]
    synthetic = all(b.source == "synthetic" for b in bars)
    return {
        "results": rows,
        "signal_count": len(tape),
        "signal_sha256": hashlib.sha256(json.dumps(tape, sort_keys=True).encode()).hexdigest(),
        "conclusion": "합성 데이터 · 수익성과 최적 체결 방식 판단 불가"
        if synthetic
        else "과거 봉 기반 근사 비교 · 실시간 호가·틱 및 독립 기간 검증 전 우위 확정 불가",
        "assumptions": [
            "세 방식에 동일한 방향 신호를 공급. 보유·위험 제한과 보호 청산은 각 장부에 적용.",
            "봉 재생은 호가·잔량·CVD를 복원하지 않음. 스프레드는 비용 가정.",
            "수동 지정가는 다음 봉이 가격을 엄격히 통과할 때 지정가로 모의체결. 실제 대기열은 알 수 없음.",
            "미체결 기회손실은 접수한 주문의 미체결 수량 × 60초 이후 가격 변화. 음수는 손실 회피. 확정 손익 아님.",
            "체결률은 수량 기준, 미체결률은 주문 의도 기준. 교체 주문은 하나로 묶음.",
            "순손익에 잔여 보유 평가손익 포함. 수수료는 모든 체결 포함. 강제 마지막 청산 없음.",
        ],
    }


def replay_events(events, config, mode="LIMIT_PASSIVE"):
    """JSONL schema: time, kind=quote|trade|bars, data. Chronological arrival.

    bars.data: list of closed Bar dicts for a single interval end;
    quote.data: Toss bids/asks/timestamp; trade.data: price/volume/timestamp.
    Tick volume never reused to fill an order created at the same timestamp.
    """
    if mode not in ExecutionPolicy.MODES:
        raise ValueError("INVALID_EXECUTION_MODE")
    c = config.model_copy(update={"data_source": "toss", "paper_execution_mode": mode})
    p, micro = PaperPortfolio(c), Microstructure(c)
    p.s["strategy"] = "directional"
    history = {s: [] for s in c.symbols}
    last = None
    for e in events:
        now = timestamp(e["time"])
        if last and now < last:
            raise ValueError("UNSORTED_EVENTS")
        last = now
        if e["kind"] == "quote":
            if micro.on_quote(e["data"], now):
                snap = micro.snapshot(now)
                p.s["microstructure"] = snap
                p.s["quotes"]["SOXL"] = {"bid": snap["bid"], "ask": snap["ask"]}
                if snap["quote_valid"] and session(now)["open"]:
                    p.refresh_passive(now, snap["bid"], snap["ask"])
        elif e["kind"] == "trade":
            d = e["data"]
            t = timestamp(d["timestamp"])
            if not 0 <= (now - t).total_seconds() <= c.stale_seconds:
                raise ValueError("INVALID_EVENT_TIME")
            price, volume = float(d["price"]), float(d["volume"])
            if micro.on_trade(price, volume, t):
                p.s["last_tick"] = d["timestamp"]
                snap = micro.snapshot(t)
                if snap["quote_valid"] and session(t)["open"]:
                    b = Bar("SOXL", d["timestamp"], price, price, price, price, volume, "toss_tick")
                    p.execute_pending(b, snap["bid"], snap["ask"])
        elif e["kind"] == "bars":
            batch = [Bar(**b) for b in e["data"]]
            for b in batch:
                b.validate()
                if timestamp(b.time) > now:
                    raise ValueError("FUTURE_BAR")
                if history[b.symbol] and b.time <= history[b.symbol][-1].time:
                    raise ValueError("UNSORTED_BARS")
                if regular_bar(b):
                    history[b.symbol] = (history[b.symbol] + [b])[-900:]
            b = next((x for x in batch if x.symbol == "SOXL" and regular_bar(x)), None)
            if b and 0 <= (now - timestamp(b.time)).total_seconds() <= c.stale_seconds:
                p.s["microstructure"] = micro.snapshot(now)
                # Replay uses known exchange calendar; no broker connection needed.
                p.s["source"] = "demo"
                p.on_bar(b, history, decision_time=now)
        else:
            raise ValueError("INVALID_EVENT_KIND")
    return {
        "source": "event_replay",
        "state": p.s,
        "metrics": execution_metrics(p, [b for xs in history.values() for b in xs]),
    }
