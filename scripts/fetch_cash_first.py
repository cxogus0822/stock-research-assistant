"""Public historical prices only. Never authenticates to the broker."""
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlencode


def main():
    folder = Path("data/cash-first")
    folder.mkdir(parents=True, exist_ok=True)
    for symbol in ("SOXL", "QQQ", "SMH"):
        for interval, start in (("5m", "2026-07-27"), ("1d", "2025-01-01")):
            query = urlencode(dict(period1=int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp()),
                                   period2=int(datetime(2026, 9, 22, tzinfo=timezone.utc).timestamp()),
                                   interval=interval, includePrePost="false", events="div,splits"))
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{query}"
            request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(request, timeout=40) as response:
                raw = response.read()
            data = json.loads(raw)
            if data["chart"].get("error"):
                raise ValueError(data["chart"]["error"])
            result = data["chart"]["result"][0]
            assert result["meta"]["symbol"] == symbol
            (folder / f"{symbol}-{interval}.json").write_bytes(raw)
            print(symbol, interval, len(result["timestamp"]), flush=True)


if __name__ == "__main__":
    main()
