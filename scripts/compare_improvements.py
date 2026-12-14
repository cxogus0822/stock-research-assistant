"""Offline experiment; never creates broker client or changes trading state."""

import argparse
import hashlib
import json
from pathlib import Path

from backend.app.backtest import load_csv
from backend.app.config import Settings
from backend.app.research_candidates import manifest
from backend.app.strategy_comparison import compare_strategies


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--capital", type=float, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = args.csv.read_bytes()
    cfg = Settings(_env_file=None, initial_capital=args.capital)
    pre = {
        "dataset_sha256": hashlib.sha256(raw).hexdigest(),
        "candidates": manifest(),
        "config": cfg.public(),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.with_suffix(".manifest.json").write_text(
        json.dumps(pre, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    bars = load_csv(raw.decode("utf-8"), "toss_rest")

    def progress(row):
        print(
            json.dumps(
                {k: row[k] for k in ["id", "net_pnl", "return_pct", "trades", "fees"]}, ensure_ascii=True
            ),
            flush=True,
        )

    winner, runs = compare_strategies(bars, cfg, progress=progress)
    bundle = {"result": winner, "runs": runs, "preregistered": pre}
    args.output.write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )
    print("Saved: " + str(args.output), flush=True)


if __name__ == "__main__":
    main()
