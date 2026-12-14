"""Offline SOXL/TQQQ study, with conservative admission and an explicit cash fallback."""

from dataclasses import asdict, dataclass
from datetime import timedelta

from backend.app.advanced_candidates import ADVANCED_CANDIDATES, configure, make_advanced
from backend.app.backtest import run_backtest
from backend.app.domain import timestamp
from backend.app.market import aggregate, session
from backend.app.strategies import Signal

CONTEXTS = {
    "SOXL": ("QQQ", "SMH", "NVDA", "AMD", "AVGO"),
    "TQQQ": ("QQQ", "SPY", "MSFT", "AAPL", "NVDA"),
}


@dataclass(frozen=True)
class AssetCandidate:
    id: str
    base_id: str
    label: str
    defensive: bool = False


ASSET_CANDIDATES = (
    *(AssetCandidate(c.id, c.id, c.label) for c in ADVANCED_CANDIDATES),
    AssetCandidate("defensive_orb30", "orb30_signal", "방어형 · 30분 돌파", True),
    AssetCandidate("defensive_early5", "early5_signal", "방어형 · 빠른 추세", True),
)

GATE = {
    "minimum_trades": 5, "minimum_net_pnl_exclusive": 0,
    "maximum_drawdown_pct": 1.0, "maximum_worst_day_loss_pct": 0.5,
    "require_positive_stress": True, "require_nonnegative_without_best_day": True,
}


def manifest():
    return {"candidates": [asdict(c) for c in ASSET_CANDIDATES], "contexts": CONTEXTS, "gate": GATE,
            "base_rules": [asdict(c) for c in ADVANCED_CANDIDATES],
            "defensive": {"maximum_daily_entries": 1, "max_risk_per_trade": 0.0025,
                          "max_daily_loss": 0.005, "stop_loss_pct": 0.006,
                          "minimum_efficiency": 0.35, "minimum_return_from_open": 0.003,
                          "minimum_context_return": 0.001, "maximum_vwap_distance_pct": 1.0,
                          "entry_minutes_from_open": [30, 120]}}


class DefensiveFilter:
    def __init__(self, base, symbol, contexts):
        self.base, self.symbol, self.contexts = base, symbol, contexts

    def generate_signal(self, history, holding=False):
        raw = self.base.generate_signal(history, holding)
        if raw.signal != "BUY" or holding:
            return raw  # Never delay any exit or protective stop.
        now = timestamp(raw.timestamp)
        market = session(now - timedelta(microseconds=1))
        if not market["open"]:
            return raw
        start = timestamp(market["start"])
        xs = [b for b in history[self.symbol] if start < timestamp(b.time) <= now]
        elapsed = int((now - start).total_seconds() / 60)
        closes = [xs[0].open] + [b.close for b in aggregate(xs, 5)]
        distance = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
        efficiency = (closes[-1] - closes[0]) / distance if distance else 0
        good = (30 <= elapsed <= 120 and efficiency >= 0.35
                and closes[-1] / closes[0] - 1 >= 0.003
                and raw.indicators.get("vwap_distance", 100) <= 1)
        for symbol in self.contexts[:2]:
            bs = [b for b in history[symbol] if start < timestamp(b.time) <= now]
            good &= bool(bs and bs[-1].close / bs[0].open - 1 >= 0.001)
        indicators = {**raw.indicators, "path_efficiency": efficiency, "defensive_filter_passed": good}
        return Signal(raw.strategy_name, raw.signal if good else "WAIT", raw.signal_score,
                      raw.reason if good else ["방어 조건 미충족 · 현금 대기"], indicators, raw.timestamp)


def make_config(candidate, config):
    base = next(c for c in ADVANCED_CANDIDATES if c.id == candidate.base_id)
    c = configure(base, config)
    if candidate.defensive:
        c = c.model_copy(update={"max_trades_per_day": 1, "max_risk_per_trade": min(c.max_risk_per_trade, 0.0025),
                                 "max_daily_loss": min(c.max_daily_loss, 0.005), "stop_loss_pct": 0.006})
    return c


def make_model(candidate, symbol):
    base = next(c for c in ADVANCED_CANDIDATES if c.id == candidate.base_id)
    strategy = make_advanced(base, target_symbol=symbol, context_symbols=CONTEXTS[symbol])
    return DefensiveFilter(strategy, symbol, CONTEXTS[symbol]) if candidate.defensive else strategy


def evaluate(bars, config, candidate, symbol, stress=False):
    if symbol not in CONTEXTS:
        raise ValueError("UNSUPPORTED_RESEARCH_TARGET")
    c = make_config(candidate, config)
    if stress:
        c = c.model_copy(update={"buy_commission": c.buy_commission * 2,
                                 "sell_commission": c.sell_commission * 2, "slippage_bps": 5})
    return run_backtest(bars, c, strategy_impl=make_model(candidate, symbol),
                        target_symbol=symbol, observe_directional=False)


def summarize(result, candidate, symbol):
    m = result["metrics"]
    assert result["target_symbol"] == symbol
    assert result["open_position"]["quantity"] == 0
    assert abs(sum(t["net_pnl"] for t in result["trades"]) - m["net_pnl"]) < 1e-7
    assert all(o["symbol"] == symbol and o["mode"] == "PAPER" for o in result["orders"])
    assert all(t["symbol"] == symbol and t["entry_time"][:10] == t["exit_time"][:10] for t in result["trades"])
    days = m["daily_pnl"]
    losses = [x for x in days if x["pnl"] < -1e-8]
    worst = min((x["pnl"] for x in days), default=0)
    entries = [f for f in result["fills"] if f["side"] == "BUY"]
    return {"id": candidate.id, "label": candidate.label, "symbol": symbol,
            "net_pnl": m["net_pnl"], "return_pct": m["total_return_pct"],
            "max_drawdown_pct": m["max_drawdown_pct"], "loss_days": len(losses),
            "worst_day": worst, "worst_day_pct": worst / result["config"]["initial_capital"] * 100,
            "without_best_day": m["net_pnl"] - max((d["pnl"] for d in days), default=0),
            "trades": m["total_trades"], "win_rate": m["win_rate"], "fees": m["fees"],
            "daily_pnl": days,
            "entry_quantities": sorted({f["quantity"] for f in entries}),
            "average_entry_notional": sum(f["quantity"] * f["price"] for f in entries) / len(entries) if entries else 0}


def rejection_reasons(row, stress=None):
    reasons = []
    if row["net_pnl"] <= 0:
        reasons.append("비용 차감 손익이 0 이하")
    if row["trades"] < GATE["minimum_trades"]:
        reasons.append("완료 거래 5회 미만")
    if row["max_drawdown_pct"] < -GATE["maximum_drawdown_pct"]:
        reasons.append("최대 하락률 1% 초과")
    if row["worst_day_pct"] < -GATE["maximum_worst_day_loss_pct"]:
        reasons.append("하루 손실 0.5% 초과")
    if row["without_best_day"] < -1e-8:
        reasons.append("최고 수익 하루를 제외하면 손실")
    if stress is not None and stress["net_pnl"] <= 0:
        reasons.append("수수료 2배·슬리피지 5bp에서 손실 또는 무수익")
    return reasons


def choose(rows, stresses):
    eligible = [r for r in rows if r["id"] in stresses and not rejection_reasons(r, stresses[r["id"]])]
    return sorted(eligible, key=lambda r: (-r["net_pnl"], r["id"]))[0]["id"] if eligible else "cash"
