"""Collect read-only domestic market evidence for a manual briefing draft."""

import argparse
import asyncio
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.korean_market_data import collect_market_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=20)
    args = parser.parse_args()
    snapshot = asyncio.run(collect_market_snapshot(count=args.count))
    root = Path(__file__).resolve().parents[1]
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    folder = root / "data/briefings/korean-market"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (now.strftime("%Y%m%dT%H%M%S%f%z") + ".json")
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(path.relative_to(root).as_posix())


if __name__ == "__main__":
    main()
