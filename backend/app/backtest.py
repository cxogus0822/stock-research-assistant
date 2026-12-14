import csv
import hashlib
from collections import defaultdict
from io import StringIO
from statistics import mean

import numpy as np

from backend.app.config import Settings
from backend.app.domain import Bar, timestamp
from backend.app.market import NY, regular_bar
from backend.app.portfolio import PaperPortfolio
from backend.app.strategies import STRATEGIES, RuleStrategy


def load_csv(content: str, source: str, *, target_symbol="SOXL") -> list[Bar]:
    rows = csv.DictReader(StringIO(content.lstrip("\ufeff")))
    required = {"symbol", "time", "open", "high", "low", "close", "volume"}
    if not required.issubset(set(rows.fieldnames or [])):
        raise ValueError("CSV requires symbol,time,open,high,low,close,volume (UTC interval end)")
    bars = []
    seen = set()
    last = {}
    supported = (*Settings(_env_file=None).symbols, "TQQQ", "SPY", "MSFT", "AAPL")
    for row in rows:
        from backend.app.domain import iso

        b = Bar(
            row["symbol"].upper(),
            iso(timestamp(row["time"])),
            *[float(row[x]) for x in ("open", "high", "low", "close", "volume")],
            "synthetic" if row.get("source") == "synthetic" else source,
        )
        b.validate()
        if timestamp(b.time).second or timestamp(b.time).microsecond:
            raise ValueError("CSV_REQUIRES_MINUTE_END_TIMESTAMP")
        if b.symbol not in supported:
            raise ValueError("UNSUPPORTED_SYMBOL")
        key = (b.symbol, b.time)
        if key in seen:
            raise ValueError("DUPLICATE_BAR")
        if b.symbol in last and b.time <= last[b.symbol]:
            raise ValueError("UNSORTED_BARS")
        seen.add(key)
        last[b.symbol] = b.time
        bars.append(b)
    if not bars or not any(b.symbol == target_symbol for b in bars):
        raise ValueError(f"{target_symbol}_DATA_REQUIRED")
    return sorted(bars, key=lambda b: (b.time, b.symbol == target_symbol))


def metrics(trades: list, curve: list, initial: float, source: str) -> dict:
    # Partial exits are aggregated to a round trip for trade statistics.
    groups = defaultdict(list)
    for t in trades:
        groups[t["entry_time"]].append(t)
    pnls = [sum(t["net_pnl"] for t in g) for g in groups.values()]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x < 0]
    end = curve[-1]["equity"] if curve else initial
    eq = [initial] + [x["equity"] for x in curve]
    peaks = np.maximum.accumulate(eq)
    dd = (np.array(eq) / peaks - 1) * 100
    days = {}
    for x in curve:
        days[timestamp(x["time"]).astimezone(NY).date().isoformat()] = x["equity"]
    daily = list(days.values())
    returns = np.diff([initial] + daily) / np.array([initial] + daily[:-1]) if daily else np.array([])
    annual = (end / initial) ** (252 / len(days)) - 1 if len(days) >= 252 and end > 0 else None
    sharpe = (
        float(np.mean(returns) / np.std(returns, ddof=1) * np.sqrt(252))
        if len(returns) >= 20 and np.std(returns) > 0
        else None
    )
    downside = np.minimum(returns, 0)
    sortino = (
        float(np.mean(returns) / np.sqrt(np.mean(downside**2)) * np.sqrt(252))
        if len(returns) >= 20 and np.any(downside)
        else None
    )
    daily_pnls = defaultdict(list)
    for g in groups.values():
        daily_pnls[timestamp(g[-1]["exit_time"]).astimezone(NY).date().isoformat()].append(
            sum(t["net_pnl"] for t in g)
        )
    ci = None
    if len(daily_pnls) >= 10 and len(pnls) >= 30:
        rng = np.random.default_rng(42)
        ds = list(daily_pnls.values())
        samples = []
        for _ in range(1000):
            sample = [x for i in rng.integers(0, len(ds), len(ds)) for x in ds[i]]
            samples.append(mean(sample))
        ci = [float(x) for x in np.quantile(samples, [0.025, 0.975])]

    def streak(positive):
        best = current = 0
        for x in pnls:
            current = current + 1 if (x > 0 if positive else x < 0) else 0
            best = max(best, current)
        return best

    expectancy = mean(pnls) if pnls else None
    return {
        "total_return_pct": (end / initial - 1) * 100,
        "cagr": annual,
        "annualized_return": annual,
        "win_rate": len(wins) / len(pnls) * 100 if pnls else None,
        "average_win": mean(wins) if wins else None,
        "average_loss": mean(losses) if losses else None,
        "expectancy": expectancy,
        "profit_factor": sum(wins) / abs(sum(losses)) if losses else None,
        "max_drawdown_pct": float(min(dd)),
        "sharpe": sharpe,
        "sortino": sortino,
        "total_trades": len(pnls),
        "average_holding_minutes": mean(t["holding_minutes"] for t in trades) if trades else None,
        "net_pnl": end - initial,
        "realized_pnl": sum(pnls),
        "gross_pnl": sum(t["gross_pnl"] for t in trades),
        "fees": sum(t["fees"] for t in trades),
        "slippage_cost": sum(t["slippage"] for t in trades),
        "average_net_pnl": expectancy,
        "largest_win": max(wins) if wins else None,
        "largest_loss": min(losses) if losses else None,
        "consecutive_wins": streak(True),
        "consecutive_losses": streak(False),
        "expectancy_ci95_day_bootstrap": ci,
        "edge_conclusion": "SYNTHETIC — 수익성 판단 불가"
        if source == "synthetic"
        else "비용 차감 후 음의 기대값"
        if expectancy is not None and expectancy <= 0
        else "양의 표본 기대값 · 독립 표본 및 다중검정 검증 필요"
        if ci and ci[0] > 0
        else "통계적 근거 부족",
        "daily_pnl": [
            {"date": d, "pnl": v - (daily[i - 1] if i else initial)} for i, (d, v) in enumerate(days.items())
        ],
        "drawdown": [{"time": x["time"], "value": float(dd[i + 1])} for i, x in enumerate(curve)],
    }


def run_backtest(
    bars: list[Bar], config: Settings, strategy="multifactor", threshold=7, *, strategy_impl=None,
    target_symbol="SOXL", observe_directional=True, research_exit=None
) -> dict:
    if strategy not in STRATEGIES and strategy != "directional":
        raise ValueError("UNKNOWN_STRATEGY")
    if target_symbol != "SOXL" and (strategy_impl is None or observe_directional):
        raise ValueError("TARGET_REQUIRES_EXPLICIT_RESEARCH_STRATEGY")
    history = {s: [] for s in {*config.symbols, *(b.symbol for b in bars)}}
    p = PaperPortfolio(config, symbol=target_symbol, observe_directional=observe_directional)
    p.s["strategy"] = strategy
    grouped = defaultdict(list)
    for b in bars:
        b.validate()
        if regular_bar(b):
            grouped[b.time].append(b)
    # A per-run strategy avoids global parameter races between jobs.
    local_strategy = strategy_impl or RuleStrategy(strategy, threshold)
    for time, batch in sorted(grouped.items()):
        for b in batch:
            history[b.symbol].append(b)
            history[b.symbol] = history[b.symbol][-900:]
        soxl = next((b for b in batch if b.symbol == target_symbol), None)
        if not soxl:
            continue
        # Bar-only experiments have scenario spread, never invented book sizes/CVD.
        p.s["quotes"][target_symbol] = {
            "bid": soxl.close * (1 - config.spread_bps / 20000),
            "ask": soxl.close * (1 + config.spread_bps / 20000),
        }
        p.s["last_tick"] = time
        p.on_bar(soxl, history, strategy_impl=local_strategy, research_exit=research_exit)
    curve = p.s["equity_curve"]
    source = "synthetic" if all(b.source == "synthetic" for b in bars) else "imported"
    result = metrics(p.s["trades"], curve, config.initial_capital, source)
    benchmarks = {}
    for symbol in (target_symbol, "QQQ"):
        xs = [b for b in bars if b.symbol == symbol and regular_bar(b)]
        if xs:
            benchmarks[symbol] = (xs[-1].close / xs[0].open - 1) * 100
    fingerprint = hashlib.sha256("".join(str(b.dict()) for b in bars).encode()).hexdigest()
    return {
        "metrics": result,
        "trades": p.s["trades"],
        "orders": p.s["orders"],
        "curve": curve,
        "benchmark_gross_return_pct": benchmarks,
        "source": source,
        "dataset_sha256": fingerprint,
        "strategy": strategy,
        "target_symbol": target_symbol,
        "threshold": threshold,
        "config": config.public(),
        "open_position": p.s["position"],
        "total_fees_including_open": p.s["fees"],
        "fills": p.s["fills"],
        "decisions": p.s["decision_history"],
        "execution_mode": p.s["execution_mode"],
        "assumptions": [
            "수동 지정가: 다음 봉의 엄격한 가격 통과 시 지정가로 모의체결. 실제 대기열은 미상."
            if config.paper_execution_mode == "LIMIT_PASSIVE"
            else "Signal at closed bar; earliest execution is next bar open plus costs.",
            "Volume participation estimated from completed next bar; queue/latency not modeled.",
            "Stops evaluated on close; gap loss can exceed intended risk.",
            "No artificial final liquidation; final equity marks remaining position to last close.",
            "Adjusted bars, surviving fixed basket: selection/survivorship and corporate-action bias require review.",
            "Estimated spread; commissions are scenario inputs, not verified account billing.",
            "CAGR only for >=252 sessions; Sharpe/Sortino only for >=20 sessions.",
        ],
    }


def walk_forward(bars: list[Bar], config: Settings, strategy: str, train_days=4, test_days=2) -> dict:
    dates = sorted({timestamp(b.time).astimezone(NY).date().isoformat() for b in bars})
    if len(dates) < train_days + test_days + 2:
        raise ValueError("At least train + test + 2 holdout sessions required")
    holdout_days = dates[-2:]
    development = dates[:-2]
    folds = []
    chosen = 7.0
    candidates = (5.0, 7.0, 9.0) if strategy == "multifactor" else (7.0,)
    for end in range(train_days, len(development) - test_days + 1, test_days):
        train = development[end - train_days : end]
        test = development[end : end + test_days]

        def select(ds):
            return [b for b in bars if timestamp(b.time).astimezone(NY).date().isoformat() in ds]

        scores = []
        for threshold in candidates:
            result = run_backtest(select(train), config, strategy, threshold)
            scores.append(
                {
                    "threshold": threshold,
                    "net_pnl": result["metrics"]["net_pnl"],
                    "trades": result["metrics"]["total_trades"],
                }
            )
        chosen = max(scores, key=lambda x: x["net_pnl"])["threshold"]
        test_result = run_backtest(select(test), config, strategy, chosen)
        folds.append(
            {
                "train_dates": train,
                "test_dates": test,
                "candidates": scores,
                "selected_threshold": chosen,
                "test_metrics": test_result["metrics"],
            }
        )
    holdout = run_backtest(
        [b for b in bars if timestamp(b.time).astimezone(NY).date().isoformat() in holdout_days],
        config,
        strategy,
        chosen,
    )
    return {
        "folds": folds,
        "holdout_dates": holdout_days,
        "holdout": holdout,
        "locked_threshold": chosen,
        "warning": "Holdout is evaluated only after training selection. Repeated human changes after viewing it contaminate the holdout. Register a new unseen period for further research.",
    }
