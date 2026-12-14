"""Explainable baseline; sigmoid is a model score, never calibrated win odds."""

import math
import time
from statistics import mean, pstdev

from backend.app.domain import timestamp
from backend.app.market import NY
from backend.app.strategies import Signal, ema


def symbol_features(bars, at):
    day = timestamp(at).astimezone(NY).date()
    xs = []
    for b in reversed(bars):
        if b.time > at:
            continue
        if timestamp(b.time).astimezone(NY).date() != day:
            break
        xs.append(b)
    xs.reverse()
    if len(xs) < 21 or (timestamp(at) - timestamp(xs[-1].time)).total_seconds() > 60:
        return None
    # Returns must measure elapsed minutes, not merely a number of received rows.
    recent = xs[-21:]
    if any((timestamp(y.time) - timestamp(x.time)).total_seconds() != 60 for x, y in zip(recent, recent[1:])):
        return None
    p = xs[-1].close
    volume = sum(b.volume for b in xs)
    if volume <= 0:
        return None
    vwap = sum((b.high + b.low + b.close) / 3 * b.volume for b in xs) / volume
    closes = [b.close for b in xs[-100:]]
    return {
        "price": p,
        "return_1m": (p / xs[-2].close - 1) * 100,
        "return_5m": (p / xs[-6].close - 1) * 100,
        "return_15m": (p / xs[-16].close - 1) * 100,
        "momentum": (p / xs[-6].close - 1) * 100,
        "volume": xs[-1].volume,
        "vwap": vwap,
        "vwap_position": (p / vwap - 1) * 100,
        "trend": (ema(closes, 9) / ema(closes, 20) - 1) * 100,
        "volatility": pstdev([(y / x - 1) * 100 for x, y in zip(closes, closes[1:])]),
        "volume_ratio": xs[-1].volume / max(1, mean(b.volume for b in xs[-21:-1])),
    }


class DirectionalModel:
    def __init__(self, config):
        self.c = config

    def evaluate(self, history, micro=None, holding=False):
        start = time.perf_counter()
        at = history["SOXL"][-1].time if history.get("SOXL") else ""
        context = {s: symbol_features(history.get(s, []), at) if at else None for s in self.c.symbols}
        feature_ms = (time.perf_counter() - start) * 1000
        micro = micro or {}
        decision = {
            "timestamp": at,
            "signal": "WAIT",
            "buy_score": None,
            "sell_score": None,
            "score_label": "방향 점수 · 성공 확률 아님",
            "regime": "WARMING_UP",
            "expected_move_bps": None,
            "estimated_cost_bps": None,
            "edge_bps": None,
            "move_label": "최근 5분 움직임 기반 가정 · 보정된 예측 아님",
            "context": context,
            "micro": micro,
            "contributions": {},
            "reasons": [],
            "latency": {"feature_ms": feature_ms, "decision_ms": 0},
            "blocked": None,
        }
        if any(x is None for x in context.values()):
            decision["reasons"] = ["6개 종목의 당일 연속 1분봉 21개와 최신 데이터가 필요합니다."]
        else:
            f = context["SOXL"]

            def clip(x):
                return max(-1, min(1, x))

            values = {
                "soxl": clip(f["momentum"] / 0.5),
                "smh": clip(context["SMH"]["momentum"] / 0.25),
                "nvda": clip(context["NVDA"]["momentum"] / 0.4),
                "qqq": clip(context["QQQ"]["trend"] / 0.1),
                "vwap": clip(f["vwap_position"] / 0.3),
                "book": micro.get("book_imbalance") if micro.get("quote_valid") else None,
                "flow": micro.get("estimated_flow_ratio"),
                "volume": clip(f["volume_ratio"] - 1) * clip(f["momentum"] / 0.5),
            }
            parts = {k: v * self.c.directional_weights[k] for k, v in values.items() if v is not None}
            raw = sum(parts.values())
            buy = 1 / (1 + math.exp(-max(-30, min(30, raw))))
            spread = micro.get("spread_bps")
            estimated_spread = spread is None
            spread = self.c.spread_bps if spread is None else spread
            # Round trip: both commissions, full spread, both slippage legs, sale levies.
            cost = (
                (self.c.buy_commission + self.c.sell_commission + self.c.sec_fee) * 10000
                + spread
                + 2 * self.c.slippage_bps
                + self.c.other_fees_per_share / f["price"] * 10000
            )
            expected = abs(f["return_5m"]) * 100 * self.c.expected_move_factor
            edge = expected - cost
            action = (
                "BUY"
                if buy >= self.c.directional_threshold
                else ("SELL" if 1 - buy >= self.c.directional_threshold else "WAIT")
            )
            reasons = [
                f"SOXL 5분 {f['momentum']:+.2f}% · SMH {context['SMH']['momentum']:+.2f}% · NVDA {context['NVDA']['momentum']:+.2f}%",
                f"QQQ 추세 {context['QQQ']['trend']:+.3f}% · VWAP 거리 {f['vwap_position']:+.2f}% · 거래량 {f['volume_ratio']:.2f}배",
            ]
            if values["book"] is None:
                reasons.append("최신 호가 잔량 없음 · 호가 항목은 점수에서 제외")
            if values["flow"] is None:
                reasons.append("추정 체결 흐름 표본 없음 · 흐름 항목은 점수에서 제외")
            regime = (
                "HIGH_VOLATILITY"
                if f["volatility"] > self.c.directional_max_volatility_pct
                else (
                    "BULL_TREND"
                    if f["trend"] > 0 and f["vwap_position"] > 0
                    else "BEAR_TREND"
                    if f["trend"] < 0 and f["vwap_position"] < 0
                    else "SIDEWAYS"
                )
            )
            if edge <= self.c.minimum_edge_bps:
                action = "WAIT"
                reasons.append(
                    f"예상 움직임 {expected:.1f}bp − 왕복 비용 {cost:.1f}bp = {edge:.1f}bp · 최소 여유 미달"
                )
            if spread > self.c.directional_max_spread_bps or regime == "HIGH_VOLATILITY":
                action = "WAIT"
                reasons.append("스프레드 또는 변동성 한도 초과")
            if action == "SELL" and not holding:
                action = "WAIT"
                reasons.append("하락 방향 점수 우세 · 보유 주식 없음 · 공매도하지 않음")
            if action == "WAIT" and not reasons[-1].endswith("공매도하지 않음"):
                reasons.append("충분한 방향 점수와 비용 차감 후 여유가 있을 때만 거래")
            decision.update(
                signal=action,
                buy_score=buy,
                sell_score=1 - buy,
                regime=regime,
                expected_move_bps=expected,
                estimated_cost_bps=cost,
                edge_bps=edge,
                spread_estimated=estimated_spread,
                contributions=parts,
                reasons=reasons,
            )
        decision["latency"]["decision_ms"] = (time.perf_counter() - start) * 1000
        return decision

    @staticmethod
    def signal(decision):
        f = decision["context"].get("SOXL") or {}
        return Signal(
            "directional",
            decision["signal"],
            (decision["buy_score"] or 0.5) * 10,
            decision["reasons"],
            {**f, "regime": decision["regime"], "edge_bps": decision["edge_bps"]},
            decision["timestamp"],
        )
