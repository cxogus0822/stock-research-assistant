"""Compare three fixed changes using existing data; this is NOT unseen validation."""

import hashlib
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from backend.app.asset_research import CONTEXTS
from backend.app.backtest import load_csv, run_backtest
from backend.app.config import Settings
from backend.app.entry_audit import VARIANTS, RequiredTrend, audit_result
from backend.app.strategies import RuleStrategy

ROOT = Path("data/entry-audit")
SOURCE = Path("data/asset-comparison")


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def run(period, symbol, variant):
    v = VARIANTS[variant]
    bars = load_csv((SOURCE / f"{period}.csv").read_text(encoding="utf-8"), "toss_rest", target_symbol=symbol)
    c = Settings(_env_file=None, initial_capital=739.12, paper_reentry_cooldown_minutes=v["cooldown"])
    model = (RequiredTrend(symbol, CONTEXTS[symbol]) if v["required_trend"] else
             RuleStrategy("multifactor", target_symbol=symbol, context_symbols=CONTEXTS[symbol]))
    result = run_backtest(bars, c, strategy_impl=model, target_symbol=symbol, observe_directional=False)
    assert result["open_position"]["quantity"] == 0
    assert abs(sum(t["net_pnl"] for t in result["trades"]) - result["metrics"]["net_pnl"]) < 1e-7
    assert all(o["symbol"] == symbol for o in result["orders"])
    save(ROOT / f"{period}-{symbol}-{variant}.json", result)
    return {"period": period, "symbol": symbol, "variant": variant, **audit_result(result)}


def main():
    if (ROOT / "manifest.json").exists():
        raise SystemExit("Existing audit preserved")
    save(ROOT / "manifest.json", {"variants": VARIANTS, "capital_usd": 739.12,
         "protocol": "Diagnostic ablation on already examined data. No parameter tuning, live deployment or claim of independent validation.",
         "data_sha256": {p: hashlib.sha256((SOURCE / f"{p}.csv").read_bytes()).hexdigest()
                         for p in ("train", "week", "day")}})
    rows = []
    for p in ("train", "week", "day"):
        for s in CONTEXTS:
            baseline = json.loads((SOURCE / p / f"{s}-corrected.json").read_text(encoding="utf-8"))
            rows.append({"period": p, "symbol": s, "variant": "baseline", **audit_result(baseline)})
    with ProcessPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(run, p, s, v) for p in ("train", "week", "day") for s in CONTEXTS for v in VARIANTS]
        for f in as_completed(futures):
            row = f.result()
            rows.append(row)
            print(json.dumps({k: row[k] for k in ("period", "symbol", "variant", "metrics")}), flush=True)
    save(ROOT / "summary.json", rows)
    save(Path("../entry-logic-audit-results.json"), rows)


if __name__ == "__main__":
    main()
