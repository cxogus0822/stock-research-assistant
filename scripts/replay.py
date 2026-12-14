"""python -m scripts.replay --csv ... --output ... | --events ... --mode ...

No .env credentials, broker adapter, network calls or live ledger are used.
"""

import argparse
import json
from pathlib import Path

from backend.app.backtest import load_csv
from backend.app.config import Settings
from backend.app.market import synthetic_bars
from backend.app.replay import compare_execution, replay_events


def main():
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv")
    source.add_argument("--events")
    source.add_argument("--synthetic", action="store_true")
    parser.add_argument(
        "--mode", choices=["MARKET", "LIMIT_PASSIVE", "LIMIT_AGGRESSIVE"], default="LIMIT_PASSIVE"
    )
    parser.add_argument("--strategy", default="directional")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    config = Settings(_env_file=None)
    if args.events:
        events = [
            json.loads(row)
            for row in Path(args.events).read_text(encoding="utf-8-sig").splitlines()
            if row.strip()
        ]
        result = replay_events(events, config, args.mode)
    else:
        bars = (
            synthetic_bars(12)
            if args.synthetic
            else load_csv(Path(args.csv).read_text(encoding="utf-8-sig"), "imported")
        )
        result = compare_execution(bars, config, args.strategy)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print("Replay saved:", out)


if __name__ == "__main__":
    main()
