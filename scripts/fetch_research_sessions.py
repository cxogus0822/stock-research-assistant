"""Read-only historical download; requires the engine to be stopped.

Shares the engine's exclusive lock: never invalidate its active token.
"""

import argparse
import asyncio
import csv
import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

from backend.app.broker_runtime import broker_session
from backend.app.config import Settings
from backend.app.domain import timestamp, utcnow
from backend.app.market import calendar
from backend.app.toss import TossClient


async def fetch(start, end, output, symbols=None, *, runtime=None):
    if date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError("INVALID_SESSION_RANGE")
    cal = calendar()
    sessions = []
    cutoff = utcnow()
    for day in cal.sessions_in_range(start, end):
        begin = cal.session_open(day).to_pydatetime()
        finish = cal.session_close(day).to_pydatetime()
        if finish >= cutoff:
            raise ValueError("COMPLETED_SESSIONS_ONLY")
        sessions.append((day, begin, finish))
    rows, checks = [], []
    async with broker_session(
        Settings(), runtime=runtime, client_factory=TossClient, priority="background",
    ) as client:
        for day, begin, finish in sessions:
            count = int((finish - begin).total_seconds() / 60)
            expected = {begin + timedelta(minutes=i) for i in range(1, count + 1)}
            for symbol in symbols or client.c.symbols:
                raw = await client.candles(symbol, pages=(count + 199) // 200, before=finish.isoformat())
                xs = [b for b in raw if begin < timestamp(b.time) <= finish]
                if len(xs) != count or {timestamp(b.time) for b in xs} != expected:
                    raise ValueError(f"INCOMPLETE_SESSION:{day.date()}:{symbol}:{len(xs)}")
                rows.extend(xs)
                checks.append({"date": str(day.date()), "symbol": symbol, "bars": len(xs), "missing": 0})
            print(json.dumps({"session": str(day.date()), "status": "complete"}), flush=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["symbol", "time", "open", "high", "low", "close", "volume", "source"])
        writer.writeheader()
        writer.writerows(b.dict() for b in sorted(rows, key=lambda b: (b.time, b.symbol)))
    output.with_suffix(".quality.json").write_text(json.dumps({
        "start": start, "end": end, "checks": checks, "rows": len(rows),
        "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "source": "Toss adjusted official 1m end-stamped bars",
    }, indent=2), encoding="utf-8")
    print(json.dumps({"saved": str(output), "rows": len(rows)}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--symbols", nargs="+", choices=("SOXL", "TQQQ", "QQQ", "SPY", "SMH", "NVDA", "AMD", "AVGO", "MSFT", "AAPL"))
    args = parser.parse_args()
    asyncio.run(fetch(args.start, args.end, args.output, args.symbols))


if __name__ == "__main__":
    main()
