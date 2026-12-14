"""Accelerated persistence/restart/replay test; not a substitute for a live multi-day soak."""

import json
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from backend.app.config import Settings
from backend.app.engine import TradingEngine
from backend.app.market import synthetic_bars
from backend.app.storage import Store


def main():
    start = time.perf_counter()
    with tempfile.TemporaryDirectory() as temp:
        c = Settings(_env_file=None, database_url="sqlite:///" + str(Path(temp) / "soak.db"))
        db = Store(c.database_url)
        engine = TradingEngine(c, db)
        grouped = defaultdict(list)
        for b in synthetic_bars(12):
            grouped[b.time].append(b)
        restarts = 0
        for i, (_, bars) in enumerate(sorted(grouped.items())):
            if i and i % 780 == 0:
                engine.persist()
                engine = TradingEngine(c, db)
                restarts += 1
            engine.s.update(ws_status="CONNECTED", reconciled=True)
            engine.ingest(bars, simulate=True)
            s = engine.s
            assert s["cash"] >= 0 and s["position"]["quantity"] >= 0
            ids = [o["client_order_id"] for o in s["orders"]]
            assert len(ids) == len(set(ids))
            assert s["daily_entries"] <= c.max_trades_per_day
            px = (
                bars[-1].close
                if bars[-1].symbol == "SOXL"
                else next(b.close for b in bars if b.symbol == "SOXL")
            )
            assert (
                abs(
                    engine.p.equity(px)
                    - (
                        c.initial_capital
                        + s["realized"]
                        + (px - s["position"]["average_price"]) * s["position"]["quantity"]
                        - s["position"]["entry_fees"]
                    )
                )
                < 1e-6
            )
        result = {
            "synthetic_sessions": 12,
            "bar_batches": len(grouped),
            "restarts": restarts,
            "orders": len(engine.s["orders"]),
            "trades": len(engine.s["trades"]),
            "elapsed_seconds": time.perf_counter() - start,
            "status": "PASSED",
            "limitations": "Accelerated synthetic test; no live broker or multi-day wall-clock claim.",
        }
        db.engine.dispose()
    Path("docs/soak-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
