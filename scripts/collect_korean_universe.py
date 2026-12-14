"""Save a read-only, full KOSPI/KOSDAQ common-stock list for future screening."""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.korean_universe import collect_universe


def main():
    result = asyncio.run(collect_universe())
    root = Path(__file__).resolve().parents[1]
    folder = root / "data/briefings/korean-universe"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%dT%H%M%S%f%z") + ".json")
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(path.relative_to(root).as_posix())


if __name__ == "__main__":
    main()
