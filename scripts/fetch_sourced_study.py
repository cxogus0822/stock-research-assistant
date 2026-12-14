"""Public history only; no broker token or live account access."""
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request,urlopen


def main():
    folder=Path("data/sourced-study")
    folder.mkdir(exist_ok=True)
    for symbol in ("SOXL","TQQQ"):
        for interval,start in (("60m","2024-09-24"),("1d","2024-01-01"),("5m","2026-07-27")):
            if symbol=="SOXL" and interval=="5m":
                (folder/f"{symbol}-{interval}.json").write_bytes(Path("data/cash-first/SOXL-5m.json").read_bytes())
                continue
            query=urlencode(dict(period1=int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp()),
                                 period2=int(datetime(2026,9,22,tzinfo=timezone.utc).timestamp()),
                                 interval=interval,includePrePost="false",events="div,splits"))
            url=f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{query}"
            with urlopen(Request(url,headers={"User-Agent":"Mozilla/5.0"}),timeout=40) as response: raw=response.read()
            obj=json.loads(raw)
            if obj["chart"].get("error"): raise ValueError(obj["chart"]["error"])
            assert obj["chart"]["result"][0]["meta"]["symbol"]==symbol
            (folder/f"{symbol}-{interval}.json").write_bytes(raw)
            print(symbol,interval,len(obj["chart"]["result"][0]["timestamp"]),flush=True)


if __name__=="__main__": main()
