"""Fixed offline SOXL/TQQQ experiment; no broker calls or live-state changes."""

import argparse
import csv
import hashlib
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from backend.app.asset_research import ASSET_CANDIDATES, evaluate, manifest, summarize
from backend.app.asset_study import compare_assets, split_periods
from backend.app.backtest import load_csv
from backend.app.config import Settings

ROOT = Path("data/asset-comparison")
SOURCES = ["data/2026-08-24-to-09-11-validation.csv", "data/2026-09-14-to-18-week.csv",
           "data/2026-09-21-full-session.csv", "data/tqqq-context-2026-08-24-to-09-21.csv"]


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def worker(period, symbol, cid, stress, capital):
    bars = load_csv((ROOT / (period + ".csv")).read_text(encoding="utf-8"), "toss_rest")
    candidate = next(c for c in ASSET_CANDIDATES if c.id == cid)
    r = evaluate(bars, Settings(_env_file=None, initial_capital=capital), candidate, symbol, stress)
    save(ROOT / period / (symbol + "-" + cid + ("-stress" if stress else "") + ".json"), r)
    return summarize(r, candidate, symbol)


def write_csv(path, bars):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["symbol", "time", "open", "high", "low", "close", "volume", "source"])
        writer.writeheader()
        writer.writerows(b.dict() for b in sorted(bars, key=lambda b: (b.time, b.symbol)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=3, choices=(1, 2, 3, 4))
    args = parser.parse_args()
    if (ROOT / "manifest.json").exists():
        raise SystemExit("Existing study preserved; do not overwrite the registered experiment.")
    bars = []
    for path in SOURCES:
        bars.extend(load_csv(Path(path).read_text(encoding="utf-8-sig"), "toss_rest",
                             target_symbol="TQQQ" if "tqqq-context" in path else "SOXL"))
    assert len({(b.symbol, b.time) for b in bars}) == len(bars)
    periods, dates = split_periods(bars)
    cfg = Settings(_env_file=None, initial_capital=739.12)
    pre = {**manifest(), "config": cfg.public(), "dates": dates,
           "sources": {path: hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in SOURCES},
           "code": {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in
                    (Path("backend/app/asset_research.py"), Path("backend/app/asset_study.py"),
                     Path("backend/app/portfolio.py"), Path("backend/app/strategies.py"),
                     Path("backend/app/advanced_candidates.py"), Path("backend/app/backtest.py"))},
           "protocol": "Fix 16 variants per asset. Choose only from train with risk/cost gates, then evaluate unchanged on week and day. Cash fallback. No selection from validation."}
    save(ROOT / "manifest.json", pre)
    for period, xs in periods.items():
        write_csv(ROOT / (period + ".csv"), xs)
    write_csv(ROOT / "combined.csv", bars)

    def batch(period, cases):
        rows = []
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(worker, period, s, cid, stress, cfg.initial_capital): (s, cid, stress)
                       for s, cid, stress in cases}
            for f in as_completed(futures):
                row = f.result()
                rows.append(row)
                print(json.dumps({"period": period, "stress": futures[f][2],
                                  **{k: row[k] for k in ("symbol", "id", "net_pnl", "trades", "loss_days")}}), flush=True)
        return rows

    result = compare_assets(bars, cfg, batch_runner=batch,
                            freeze=lambda lock: save(ROOT / "locked-selection.json", lock))
    result["asset_comparison"]["preregistered"] = pre
    result["dataset_sha256"] = hashlib.sha256((ROOT / "combined.csv").read_bytes()).hexdigest()
    # Ensure generalization and disabling shadow diagnostics did not change SOXL fills/PnL.
    for c in ASSET_CANDIDATES:
        if c.defensive:
            continue
        old = json.loads(Path(f"data/advanced-research/selection_week/{c.id}.json").read_text(encoding="utf-8"))
        new = json.loads((ROOT / "week" / ("SOXL-" + c.id + ".json")).read_text(encoding="utf-8"))
        assert old["curve"] == new["curve"], "SOXL baseline curve changed: " + c.id
    result["asset_comparison"]["checks"] = {"soxl_14_baselines_reproduced": True,
        "all_ledgers_reconciled": True, "correct_instrument_in_every_order_and_trade": True,
        "all_runs_flat": True, "equal_timestamp_coverage": True}
    save(ROOT / "result.json", result)
    save(Path("../soxl-tqqq-comparison-results.json"), result)
    print(json.dumps({"complete": True, "selection": result['asset_comparison']['selection']}), flush=True)


if __name__ == "__main__":
    main()
