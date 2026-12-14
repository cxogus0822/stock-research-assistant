"""Offline fixed-candidate study; freezes weekly selection before other periods.

python -m scripts.research_expansion --workers 3
No broker client, credentials, live state or orders are accessed.
"""

import argparse
import hashlib
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

from backend.app.advanced_candidates import ADVANCED_CANDIDATES, configure, make_advanced
from backend.app.backtest import load_csv, run_backtest
from backend.app.config import Settings
from backend.app.strategy_comparison import reference_benchmarks

PERIODS = {
    "selection_week": "data/2026-09-14-to-18-week.csv",
    "earlier_validation": "data/2026-08-24-to-09-11-validation.csv",
    "later_check": "data/2026-09-21-full-session.csv",
}
ROOT = Path("data/advanced-research")


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def load_bars(period):
    return load_csv(Path(PERIODS[period]).read_text(encoding="utf-8-sig"), "toss_rest")


def summarize(c, r):
    m = r["metrics"]
    assert r["open_position"]["quantity"] == 0, "Unexpected overnight position"
    assert abs(sum(t["net_pnl"] for t in r["trades"]) - m["net_pnl"]) < 1e-7
    assert all(o["mode"] == "PAPER" and o["quantity"] == 1 for o in r["orders"])
    for trade in r["trades"]:
        assert trade["exit_time"][:10] == trade["entry_time"][:10]
    days = m["daily_pnl"]
    return {
        "id": c.id, "label": c.label, "net_pnl": m["net_pnl"],
        "return_pct": m["total_return_pct"], "max_drawdown_pct": m["max_drawdown_pct"],
        "trades": m["total_trades"], "fees": r["total_fees_including_open"],
        "win_rate": m["win_rate"], "open_quantity": 0, "daily_pnl": days,
        "positive_days": sum(d["pnl"] > 0 for d in days),
        "worst_day": min((d["pnl"] for d in days), default=0),
        "pnl_without_best_day": m["net_pnl"] - max((d["pnl"] for d in days), default=0),
        "average_holding_minutes": m["average_holding_minutes"],
    }


def execute(period, candidate_id, stress=False):
    c = next(c for c in ADVANCED_CANDIDATES if c.id == candidate_id)
    cfg = configure(c, Settings(_env_file=None, initial_capital=739.12))
    if stress:
        cfg = cfg.model_copy(update={"buy_commission": 0.002, "sell_commission": 0.002,
                                     "slippage_bps": 5})
    r = run_backtest(load_bars(period), cfg, strategy_impl=make_advanced(c))
    row = summarize(c, r)
    save(ROOT / period / (candidate_id + ("-stress" if stress else "") + ".json"), r)
    return row


def run_period(period, workers):
    rows = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(execute, period, c.id): c.id for c in ADVANCED_CANDIDATES}
        for task in as_completed(jobs):
            row = task.result()
            rows.append(row)
            print(json.dumps({"period": period, **{k: row[k] for k in ("id", "net_pnl", "trades")}}), flush=True)
    rows.sort(key=lambda r: (-r["net_pnl"], r["id"]))
    save(ROOT / (period + "-ranking.json"), rows)
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=3, choices=(1, 2, 3, 4))
    args = parser.parse_args()
    if (ROOT / "manifest.json").exists():
        raise SystemExit("Study already exists; preserve this run. Use a new explicit study directory for new trials.")
    cfg = Settings(_env_file=None, initial_capital=739.12)
    manifest = {
        "candidates": [asdict(c) for c in ADVANCED_CANDIDATES], "config": cfg.public(),
        "datasets": {key: {"path": path, "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()}
                     for key, path in PERIODS.items()},
        "implementation_sha256": {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in
            [Path("backend/app/advanced_candidates.py"), Path("backend/app/portfolio.py"),
             Path("backend/app/backtest.py"), Path(__file__).resolve()]},
        "selection_rule": "Highest net PnL on Sep14-18; ties ordered by candidate id. Lock before other periods.",
        "validation_rule": "Report frozen winner and all candidates on Aug24-Sep11 and Sep21, no retuning.",
        "acceptance_rule": "Frozen winner net positive on both other periods and on earlier period with doubled fees + 5bp slippage; still not enough for live deployment.",
        "limitations": ["Selection week and Sep21 previously observed in other research; not pristine holdouts.",
                        "Earlier period is newly fetched but backward validation, not prospective performance.",
                        "All scenarios use the same USD739.12 and KRW1352.95 reference conversion, no historical FX trading."],
    }
    save(ROOT / "manifest.json", manifest)
    results = {"selection_week": run_period("selection_week", args.workers)}
    winner_id = results["selection_week"][0]["id"]
    save(ROOT / "locked-selection.json", {"winner_id": winner_id,
         "manifest_sha256": hashlib.sha256((ROOT / "manifest.json").read_bytes()).hexdigest()})
    for period in ("earlier_validation", "later_check"):
        results[period] = run_period(period, args.workers)
    stress = {period: execute(period, winner_id, True) for period in PERIODS}
    candidate = next(c for c in ADVANCED_CANDIDATES if c.id == winner_id)
    winner = json.loads((ROOT / "selection_week" / (winner_id + ".json")).read_text(encoding="utf-8"))
    prefix = [b for b in load_bars("selection_week") if b.time[:10] <= "2026-09-16"]
    prefix_result = run_backtest(prefix, configure(candidate, cfg), strategy_impl=make_advanced(candidate))
    assert prefix_result["curve"] == winner["curve"][:len(prefix_result["curve"])], "Prefix differs"
    previous = json.loads(Path("data/improvements-week.json").read_text(encoding="utf-8"))
    for key in ("corrected", "trend_15_trailing"):
        rerun = json.loads((ROOT / "selection_week" / (key + ".json")).read_text(encoding="utf-8"))
        assert rerun["curve"] == previous["runs"][key]["curve"], "Baseline changed"
    benchmarks = {period: reference_benchmarks(load_bars(period), cfg) for period in PERIODS}
    frozen = {period: next(r for r in rows if r["id"] == winner_id) for period, rows in results.items()}
    accepted = (all(frozen[p]["net_pnl"] > 0 for p in ("earlier_validation", "later_check"))
                and stress["earlier_validation"]["net_pnl"] > 0)
    result = {"rankings": results, "locked_winner_id": winner_id, "locked_winner": frozen,
              "stress": stress, "benchmarks": benchmarks, "manifest": manifest,
              "passed_research_gate": accepted,
              "checks": {"prefix_unchanged": True, "baselines_reproduced": True,
                         "all_trades_reconciled": True, "all_orders_one_share_paper": True,
                         "all_runs_flat": True}}
    save(ROOT / "summary.json", result)
    save(Path("../soxl-advanced-research-results.json"), result)
    print(json.dumps({"locked_winner": winner_id, "passed_research_gate": accepted,
                      "frozen_net_pnl": {p: r["net_pnl"] for p, r in frozen.items()}}), flush=True)


if __name__ == "__main__":
    main()
