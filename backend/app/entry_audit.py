"""Research-only ablation of the base multifactor entry. Never registered live."""

from backend.app.strategies import RuleStrategy, Signal

VARIANTS = {
    "required_trend": {"required_trend": True, "cooldown": 0},
    "cooldown_only": {"required_trend": False, "cooldown": 15},
    "required_trend_cooldown": {"required_trend": True, "cooldown": 15},
}


class RequiredTrend:
    """Add mandatory target conditions; leave every existing exit unchanged."""

    def __init__(self, symbol, contexts):
        self.base = RuleStrategy("multifactor", target_symbol=symbol, context_symbols=contexts)

    def generate_signal(self, history, holding=False):
        raw = self.base.generate_signal(history, holding)
        if holding or raw.signal != "BUY":
            return raw
        f = raw.indicators
        checks = {
            "종목 가격이 당일 VWAP 위": f["price"] > f["vwap"],
            "종목 EMA9가 EMA20 위": f["ema9"] > f["ema20"],
            "종목 최근 5분 상승": f["momentum"] > 0,
        }
        failed = [name for name, passed in checks.items() if not passed]
        return Signal(raw.strategy_name, "WAIT" if failed else "BUY", raw.signal_score,
                      (["필수 진입 조건 미충족: " + ", ".join(failed)] if failed else raw.reason),
                      {**f, "mandatory_entry_checks": checks}, raw.timestamp)


def audit_result(result):
    """Attribute recorded trades; groups can overlap and are not causal estimates."""
    trades = result["trades"]
    groups = {}
    predicates = {
        "below_vwap": lambda f: f["price"] <= f["vwap"],
        "ema_not_rising": lambda f: f["ema9"] <= f["ema20"],
        "nonpositive_momentum": lambda f: f["momentum"] <= 0,
    }
    for key, predicate in predicates.items():
        xs = [t for t in trades if predicate(t["signal_features"])]
        groups[key] = {"trades": len(xs), "net_pnl": sum(t["net_pnl"] for t in xs)}
    exits = {}
    for t in trades:
        reason = t["exit_reason"][0]
        key = reason if reason in {"STOP_LOSS_ON_CLOSE", "TAKE_PROFIT_ON_CLOSE",
                                  "SESSION_END_EXIT", "MAX_DAILY_LOSS_EXIT"} else "STRATEGY_EXIT"
        row = exits.setdefault(key, {"trades": 0, "net_pnl": 0})
        row["trades"] += 1
        row["net_pnl"] += t["net_pnl"]
    m = result["metrics"]
    return {"metrics": {k: m[k] for k in ("gross_pnl", "fees", "net_pnl", "total_trades",
            "max_drawdown_pct", "win_rate", "average_holding_minutes")},
            "entry_groups_overlapping": groups, "exits": exits}
