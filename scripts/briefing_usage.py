"""Summarize recorded provider usage without making AI calls."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def summarize(day, *, root=ROOT):
    """Count real CLI launches separately from locally deferred requests."""
    markets = defaultdict(lambda: {"statuses": Counter(), "stages": Counter(), "tokens": Counter(),
                                   "cli_calls": 0, "api_calls": 0, "providers": Counter(), "usage_records": 0})
    malformed = 0
    for path in (root / "data/briefings/ai-calls" / day).glob("*.json"):
        try:
            record = json.loads(path.read_text())
            if not isinstance(record, dict):
                raise ValueError("not an object")
        except (OSError, ValueError):
            malformed += 1
            continue
        market = record.get("market") if record.get("market") in ("KR", "US") else "OTHER"
        row = markets[market]
        row["statuses"][record.get("status", "UNKNOWN")] += 1
        if "exit_code" in record:
            row["cli_calls"] += 1
        if record.get("api_attempted"):
            row["api_calls"] += 1
        if "exit_code" in record or record.get("api_attempted"):
            row["stages"][record.get("stage", "UNKNOWN")] += 1
            row["providers"][record.get("provider", "codex") + "/" + record.get("model", "unknown")] += 1
        usage = record.get("usage")
        if isinstance(usage, dict):
            row["usage_records"] += 1
            for key in TOKENS:
                value = usage.get(key)
                if type(value) is int and value >= 0:
                    row["tokens"][key] += value
    return {
        "date_kst": day,
        "markets": {market: {
            "cli_calls": row["cli_calls"],
            "api_calls": row["api_calls"],
            "providers": dict(sorted(row["providers"].items())),
            "statuses": dict(sorted(row["statuses"].items())),
            "stages": dict(sorted(row["stages"].items())),
            "usage_records": row["usage_records"],
            "tokens": {key: row["tokens"][key] for key in TOKENS},
        } for market, row in sorted(markets.items())},
        "malformed_records": malformed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dates", nargs="+", help="Korea dates as YYYY-MM-DD")
    args = parser.parse_args()
    dates = [date.fromisoformat(value).isoformat() for value in args.dates]
    print(json.dumps([summarize(day) for day in dates], ensure_ascii=False, indent=2))
    print("입력 토큰에 캐시 입력이, 출력 토큰에 추론 출력이 포함됩니다. 각 항목을 중복 합산하지 마세요.")


if __name__ == "__main__":
    main()
