"""Run from project root: python -m scripts.research --demo --output data/result.json"""

import argparse
import asyncio
import csv
import json
from pathlib import Path

from backend.app.backtest import load_csv, run_backtest, walk_forward
from backend.app.broker_runtime import BrokerBusy, broker_session
from backend.app.config import Settings
from backend.app.market import synthetic_bars
from backend.app.toss import TossClient


async def download(config, pages, *, runtime=None):
    if type(pages) is not int or pages <= 0:
        raise ValueError("INVALID_RESEARCH_PAGES")
    async with broker_session(
        config, runtime=runtime, client_factory=TossClient, priority="background",
    ) as client:
        bars = []
        for symbol in config.symbols:
            bars.extend(await client.candles(symbol, pages=pages))
        return bars


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--strategy", default="multifactor")
    parser.add_argument("--walk-forward", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("data/backtest.json"))
    parser.add_argument("--export-demo", type=Path)
    parser.add_argument("--download-toss", type=Path)
    parser.add_argument("--pages", type=int, default=10)
    args = parser.parse_args()
    config = Settings()
    if args.download_toss:
        try:
            bars = asyncio.run(download(config, args.pages))
        except BrokerBusy:
            raise SystemExit("Stop the trading engine before downloading Toss data.") from None
        destination = args.download_toss
    elif args.demo:
        bars = synthetic_bars(12)
        destination = args.export_demo
    elif args.csv:
        bars = load_csv(args.csv.read_text(encoding="utf-8-sig"), "user_imported")
        destination = None
    else:
        parser.error("Choose --demo, --csv, or --download-toss")
    if destination:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f, fieldnames=["symbol", "time", "open", "high", "low", "close", "volume", "source"]
            )
            writer.writeheader()
            writer.writerows(b.dict() for b in sorted(bars, key=lambda x: (x.time, x.symbol)))
        print(f"Saved {len(bars)} bars: {destination}")
        if args.download_toss:
            return
    config = config.model_copy(update={"data_source": "demo"})
    result = (
        walk_forward(bars, config, args.strategy)
        if args.walk_forward
        else run_backtest(bars, config, args.strategy)
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )
    print("Research result saved:", args.output)


if __name__ == "__main__":
    main()
