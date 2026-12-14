"""Read-only KOSPI/KOSDAQ common-stock universe; no ranking or orders."""

from datetime import datetime
from zoneinfo import ZoneInfo

from backend.app.broker_runtime import broker_session
from backend.app.config import Settings
from backend.app.korean_market_data import CODE, SOURCE_URL
from backend.app.toss import TossClient

KST = ZoneInfo("Asia/Seoul")


def normalize_universe(pages, *, captured_at):
    if not isinstance(pages, dict) or set(pages) != {"KOSPI", "KOSDAQ"}:
        raise ValueError("UNIVERSE_RESPONSE_INVALID")
    try:
        captured = datetime.fromisoformat(captured_at)
    except (TypeError, ValueError):
        raise ValueError("CAPTURE_TIME_REQUIRED") from None
    if captured.tzinfo is None:
        raise ValueError("CAPTURE_TIME_REQUIRED")
    stocks, seen = [], set()
    for market in ("KOSPI", "KOSDAQ"):
        rows = pages[market]
        if not isinstance(rows, list):
            raise ValueError("UNIVERSE_RESPONSE_INVALID")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("UNIVERSE_RESPONSE_INVALID")
            code, name = row.get("symbol"), row.get("name")
            if (not isinstance(code, str) or not CODE.fullmatch(code) or code in seen
                    or not isinstance(name, str) or not name.strip()
                    or row.get("securityType") != "STOCK" or row.get("isCommonShare") is not True):
                raise ValueError("UNIVERSE_RESPONSE_INVALID")
            seen.add(code)
            stocks.append({"code": code, "name": name.strip(), "market": market})
    return {"schema_version": 1, "captured_at": captured.astimezone(KST).isoformat(),
            "source": {"name": "토스증권 Open API 전체 종목 목록", "url": SOURCE_URL},
            "counts": {market: sum(row["market"] == market for row in stocks)
                       for market in ("KOSPI", "KOSDAQ")},
            "stocks": stocks, "status": "UNIVERSE_ONLY_NO_RECOMMENDATIONS"}


async def collect_universe(*, client_factory=TossClient, runtime=None):
    config = Settings()
    if not config.dry_run or config.data_source != "toss":
        raise ValueError("READ_ONLY_TOSS_CONFIGURATION_REQUIRED")
    async with broker_session(config, runtime=runtime, client_factory=client_factory,
                              priority="foreground", operation_timeout=120) as client:
        pages = {}
        for market in ("KOSPI", "KOSDAQ"):
            pages[market] = await client.get("stocks/all", {
                "market": market, "status": "ACTIVE", "securityType": "STOCK",
                "commonShare": "true",
            })
        return normalize_universe(pages, captured_at=datetime.now(KST).isoformat())
