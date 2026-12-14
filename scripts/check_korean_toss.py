"""Read-only Korean market-data probe; never prints credentials or prices."""

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from backend.app.broker_runtime import broker_session
from backend.app.config import Settings
from backend.app.toss import TossClient


async def main(*, runtime=None):
    config = Settings()
    if not config.dry_run or config.data_source != "toss":
        raise SystemExit("READ_ONLY_TOSS_CONFIGURATION_REQUIRED")
    async with broker_session(
        config, runtime=runtime, client_factory=TossClient, priority="background",
    ) as client:
        ranking = await client.get("rankings", {
            "type": "MARKET_TRADING_AMOUNT", "marketCountry": "KR", "duration": "1d",
            "excludeInvestmentCaution": "true", "count": 5,
        })
        stocks = await client.get("stocks", {"symbols": "005930"})
        candles = await client.get("candles", {
            "symbol": "005930", "interval": "1d", "count": 65, "adjusted": "true",
        })
        calendar = await client.get("market-calendar/KR", {
            "date": datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat(),
        })
    print(json.dumps({
        "mode": "READ_ONLY", "orders_submitted": 0,
        "ranking_count": len(ranking.get("rankings", [])) if isinstance(ranking, dict) else None,
        "stock_count": len(stocks) if isinstance(stocks, list) else None,
        "daily_candle_count": len(candles.get("candles", [])) if isinstance(candles, dict) else None,
        "calendar_present": isinstance(calendar, dict) and isinstance(calendar.get("today"), dict),
    }))


if __name__ == "__main__":
    asyncio.run(main())
