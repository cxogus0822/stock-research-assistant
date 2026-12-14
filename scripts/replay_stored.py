"""Analyze already recorded public bars; no broker request or account export."""

import json
from pathlib import Path

from backend.app.config import Settings
from backend.app.domain import Bar
from backend.app.replay import compare_execution
from backend.app.storage import Store


def main():
    connection = Settings()
    rows = Store(connection.database_url).records("bars")
    bars = sorted([Bar(**r) for r in rows], key=lambda b: (b.time, b.symbol))
    if not bars:
        raise SystemExit("No recorded market bars available")
    config = Settings(_env_file=None)
    result = compare_execution(bars, config)
    result["data_summary"] = {
        "source": "previously_recorded_market_bars",
        "rows": len(bars),
        "first": bars[0].time,
        "last": bars[-1].time,
        "sessions": len({b.time[:10] for b in bars}),
        "symbol_counts": {s: sum(b.symbol == s for b in bars) for s in config.symbols},
    }
    path = Path("docs/execution-comparison-recorded.json")
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    print(
        json.dumps(
            {
                "data": result["data_summary"],
                "results": result["results"],
                "conclusion": result["conclusion"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
