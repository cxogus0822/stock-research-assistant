"""Run offline: python -m scripts.compare_laoer. Does not change engine state."""

import hashlib
import json
from pathlib import Path

from backend.app.backtest import load_csv
from backend.app.config import Settings
from backend.app.laoer_study import compare_laoer


def main():
    source = Path("data/asset-comparison/combined.csv")
    root = Path("data/laoer-comparison")
    root.mkdir(exist_ok=True)
    raw = source.read_bytes()
    c = Settings(_env_file=None, data_source="demo", initial_capital=739.12)
    result = compare_laoer(load_csv(raw.decode("utf-8"), "toss_rest"), c, include_details=True)
    details = result.pop("details")
    for name, value in details.items():
        (root / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    result["laoer_comparison"]["data_sha256"] = hashlib.sha256(raw).hexdigest()
    text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    (root / "result.json").write_text(text, encoding="utf-8")
    Path("../laoer-comparison-results.json").write_text(text, encoding="utf-8")
    for r in result["laoer_comparison"]["rows"]:
        print(json.dumps({k: r[k] for k in ("period", "symbol", "id", "net_pnl", "return_pct", "max_drawdown_pct", "fill_count", "open_quantity", "blocked_days")}), flush=True)


if __name__ == "__main__":
    main()
