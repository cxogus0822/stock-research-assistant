"""Manually combine supplied research evidence with Toss daily bars, no sends."""

import argparse
import asyncio
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.broker_runtime import broker_session
from backend.app.config import Settings
from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_market_data import SOURCE_URL
from backend.app.korean_research import build_research_report
from backend.app.toss import TossClient

KST = ZoneInfo("Asia/Seoul")


async def prepare(evidence, universe, *, runtime=None):
    settings = Settings()
    if not settings.dry_run or settings.data_source != "toss":
        raise ValueError("READ_ONLY_CONFIGURATION_REQUIRED")
    known = {r["code"]: r for r in universe["stocks"]}
    proposals = evidence["stocks"]
    if not 1 <= len(proposals) <= 100 or len({r['code'] for r in proposals}) != len(proposals):
        raise ValueError("INVALID_RESEARCH_INPUT")
    if any(r["code"] not in known for r in proposals):
        raise ValueError("NOT_IN_KOREAN_UNIVERSE")
    stocks = []
    async with broker_session(
        settings, runtime=runtime, client_factory=TossClient, priority="background",
    ) as client:
        calendar = await client.get("market-calendar/KR", {"date": datetime.now(KST).date().isoformat()})
        previous = calendar["previousBusinessDay"]["date"]
        details = await client.get("stocks", {"symbols": ",".join(r["code"] for r in proposals)})
        stock_details = {r["symbol"]: r for r in details}
        for row in proposals:
            code = row["code"]
            page = await client.get("candles", {"symbol": code, "interval": "1d", "count": 70,
                                                 "adjusted": "true"})
            raw_page = await client.get("candles", {"symbol": code, "interval": "1d", "count": 70,
                                                    "adjusted": "false"})
            warnings = await client.get(f"stocks/{code}/warnings")
            captured = datetime.now(KST)
            raw_bars = []
            for bar in raw_page["candles"]:
                stamp = datetime.fromisoformat(bar["timestamp"])
                if stamp.tzinfo is None or bar.get("currency") != "KRW":
                    raise ValueError("INVALID_KRW_CANDLE")
                day = stamp.astimezone(KST).date()
                if day < captured.date():
                    raw_bars.append({"date": day.isoformat(), "open": bar["openPrice"], "high": bar["highPrice"],
                                     "low": bar["lowPrice"], "close": bar["closePrice"], "volume": bar["volume"]})
            bars = []
            for bar in page["candles"]:
                stamp = datetime.fromisoformat(bar["timestamp"])
                if stamp.tzinfo is None:
                    raise ValueError("INVALID_CANDLE_TIMESTAMP")
                day = stamp.astimezone(KST).date()
                if day < captured.date():
                    if bar.get("currency") != "KRW":
                        raise ValueError("NOT_KRW")
                    bars.append({"date": day.isoformat(), "open": bar["openPrice"], "high": bar["highPrice"],
                                 "low": bar["lowPrice"], "close": bar["closePrice"], "volume": bar["volume"]})
            # Cross-provider consistency and corporate-action review remain explicit requirements.
            stocks.append({**row, **known[code], "bars": bars, "price_basis": "adjusted",
                           "price_verified": False,
                           "entry_prices": {"bars": raw_bars, "basis": "unadjusted", "expected_session": previous,
                                            "captured_at": captured.isoformat(), "stock": stock_details.get(code),
                                            "warnings": warnings, "source_url": SOURCE_URL},
                           "price_source": {"url": SOURCE_URL, "captured_at": captured.isoformat(),
                                            "published_at": captured.isoformat()}})
    now = datetime.now(KST)
    bundle = {"schema_version": 2, "decision_at": now.isoformat(), "universe_size": len(known),
              "selection_method": "MANUALLY_RESEARCHED_EVENT_LEADS_NOT_FULL_MARKET_SCAN", "stocks": stocks}
    for key in ("information_cutoff", "mode", "selection_method", "discovery_summary", "discovery_audit"):
        if key in evidence:
            bundle[key] = evidence[key]
    return build_research_report(bundle)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--universe", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        report = asyncio.run(prepare(read_json(args.evidence), read_json(args.universe)))
        write_private_json(args.output, report)
        print(f"검토 {report['evaluated_count']}개 / 시험 추천 조건 충족 {len(report['recommended'])}개")
    except Exception:
        print("RESEARCH_PREPARATION_FAILED: 입력 자료와 데이터 연결을 확인해주세요.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
