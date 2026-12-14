"""Read-only Toss Korean market intake for manual morning research."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from backend.app.broker_runtime import broker_session
from backend.app.config import Settings
from backend.app.korean_briefing import _positive
from backend.app.toss import TossClient

KST = ZoneInfo("Asia/Seoul")
CODE = re.compile(r"[0-9A-Z]{6}\Z")
SOURCE_URL = "https://openapi.tossinvest.com/openapi-docs/latest/openapi.json"


def normalize_market_snapshot(ranking, stocks, candles_by_code, warnings_by_code, calendar, *, captured_at):
    """Keep market evidence and a uniform adjusted daily-close input together."""
    if not isinstance(ranking, dict) or not isinstance(ranking.get("rankings"), list):
        raise ValueError("RANKING_RESPONSE_INVALID")
    if not isinstance(stocks, list) or not isinstance(calendar, dict) or not isinstance(calendar.get("today"), dict):
        raise ValueError("MARKET_RESPONSE_INVALID")
    at = datetime.fromisoformat(captured_at)
    if at.tzinfo is None:
        raise ValueError("CAPTURE_TIME_REQUIRED")
    details = {s["symbol"]: s for s in stocks if isinstance(s, dict) and isinstance(s.get("symbol"), str)}
    instruments, evidence, seen = [], [], set()
    for rank in ranking["rankings"]:
        code = rank.get("symbol") if isinstance(rank, dict) else None
        if not isinstance(code, str) or not CODE.fullmatch(code) or code in seen:
            raise ValueError("RANKING_RESPONSE_INVALID")
        seen.add(code)
        stock = details.get(code)
        warnings = warnings_by_code.get(code)
        page = candles_by_code.get(code)
        if not isinstance(stock, dict) or not isinstance(warnings, list) or not isinstance(page, dict):
            raise ValueError("MARKET_RESPONSE_INVALID")
        if stock.get("currency") != "KRW" or stock.get("market") not in ("KOSPI", "KOSDAQ"):
            raise ValueError("NOT_KOREAN_EQUITY")
        if (stock.get("securityType") != "STOCK" or stock.get("isCommonShare") is not True
                or stock.get("status") != "ACTIVE"
                or (stock.get("koreanMarketDetail") or {}).get("krxTradingSuspended") is not False
                or warnings):
            raise ValueError("INELIGIBLE_STOCK")
        if rank.get("currency") != "KRW" or not isinstance(page.get("candles"), list):
            raise ValueError("MARKET_RESPONSE_INVALID")
        bars, days = [], set()
        for candle in page["candles"]:
            if not isinstance(candle, dict) or candle.get("currency") != "KRW":
                raise ValueError("CANDLE_RESPONSE_INVALID")
            try:
                instant = datetime.fromisoformat(candle["timestamp"])
            except (KeyError, TypeError, ValueError):
                raise ValueError("CANDLE_RESPONSE_INVALID") from None
            if instant.tzinfo is None:
                raise ValueError("CANDLE_RESPONSE_INVALID")
            local = instant.astimezone(KST)
            if local.hour or local.minute or local.second or local.microsecond:
                raise ValueError("CANDLE_RESPONSE_INVALID")
            day = local.date().isoformat()
            if day in days:
                raise ValueError("DUPLICATE_SESSION")
            days.add(day)
            bars.append({"date": day, "close": _positive(candle.get("closePrice"))})
        instruments.append({"code": code, "name": stock.get("name"), "bars": bars})
        evidence.append({"code": code, "rank": rank.get("rank"),
                         "selection_type": rank.get("selection_type", "MARKET_TRADING_AMOUNT"),
                         "selection_sources": rank.get("selection_sources", []),
                         "market": stock.get("market"), "list_date": stock.get("listDate"),
                         "stock_status": stock.get("status"), "security_type": stock.get("securityType"),
                         "common_share": stock.get("isCommonShare"),
                         "trading_suspended": (stock.get("koreanMarketDetail") or {}).get("krxTradingSuspended"),
                         "warnings": [w.get("warningType") for w in warnings if isinstance(w, dict)],
                         "trading_amount_krw": rank.get("tradingAmount")})
    return {"schema_version": 1, "source": {"name": "토스증권 Open API 국내 일봉·시장 순위", "url": SOURCE_URL},
            "captured_at": at.astimezone(KST).isoformat(), "price_basis": "adjusted",
            "instruments": instruments, "market_evidence": evidence,
            "ranking_at": ranking.get("rankedAt"),
            "ranking_at_by_type": ranking.get("ranking_at_by_type"), "calendar": calendar}


def merge_candidate_rankings(amount, gainers, count):
    """Reserve half the intake for movers beyond the high-turnover leaders."""
    if not all(isinstance(page, dict) and isinstance(page.get("rankings"), list)
               for page in (amount, gainers)):
        raise ValueError("RANKING_RESPONSE_INVALID")
    ranked = {}
    for kind, page in (("MARKET_TRADING_AMOUNT", amount), ("TOP_GAINERS", gainers)):
        for row in page["rankings"]:
            if not isinstance(row, dict):
                continue
            code = row.get("symbol")
            if not isinstance(code, str) or not CODE.fullmatch(code):
                continue
            ranked.setdefault(code, []).append({"type": kind, "rank": row.get("rank"),
                                                "ranked_at": page.get("rankedAt")})
    order = []
    quota = (count + 1) // 2
    lanes = (("MARKET_TRADING_AMOUNT", amount["rankings"]), ("TOP_GAINERS", gainers["rankings"]))
    for kind, rows in lanes:
        take = quota if kind == "MARKET_TRADING_AMOUNT" else count // 2
        order.extend((kind, row) for row in rows[:take])
    for index in range(max(len(amount["rankings"]), len(gainers["rankings"]))):
        order.extend((kind, rows[index]) for kind, rows in lanes if index < len(rows))
    merged, seen = [], set()
    for kind, row in order:
        code = row.get("symbol") if isinstance(row, dict) else None
        if not isinstance(code, str) or not CODE.fullmatch(code) or code in seen:
            continue
        seen.add(code)
        merged.append({**row, "selection_type": kind, "selection_sources": ranked[code]})
        if len(merged) >= 100:
            break
    return {"rankedAt": amount.get("rankedAt"),
            "ranking_at_by_type": {"MARKET_TRADING_AMOUNT": amount.get("rankedAt"),
                                   "TOP_GAINERS": gainers.get("rankedAt")},
            "rankings": merged}


async def collect_daily_candles(client, code):
    """Read at most two official pages; the before boundary is inclusive."""
    first = await client.get("candles", {
        "symbol": code, "interval": "1d", "count": 200, "adjusted": "true",
    })
    if not isinstance(first, dict) or not isinstance(first.get("candles"), list):
        raise ValueError("CANDLE_RESPONSE_INVALID")
    pages = list(first["candles"])
    before = first.get("nextBefore")
    if before and len(pages) < 260:
        second = await client.get("candles", {
            "symbol": code, "interval": "1d", "count": 65,
            "before": before, "adjusted": "true",
        })
        if not isinstance(second, dict) or not isinstance(second.get("candles"), list):
            raise ValueError("CANDLE_RESPONSE_INVALID")
        older = second["candles"]
        if (pages and older and isinstance(older[0], dict) and isinstance(pages[-1], dict)
                and older[0].get("timestamp") == pages[-1].get("timestamp")):
            if older[0] != pages[-1]:
                raise ValueError("CANDLE_RESPONSE_INVALID")
            older = older[1:]
        pages.extend(older)
    return {"candles": pages}


async def collect_market_snapshot(*, count=20, client_factory=TossClient, runtime=None):
    """One token owner, no account or order endpoints; intended for manual runs."""
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 20:
        raise ValueError("INVALID_COUNT")
    config = Settings()
    if not config.dry_run or config.data_source != "toss":
        raise ValueError("READ_ONLY_TOSS_CONFIGURATION_REQUIRED")
    async with broker_session(config, runtime=runtime, client_factory=client_factory,
                              priority="foreground", operation_timeout=180) as client:
        now = datetime.now(KST)
        calendar = await client.get("market-calendar/KR", {"date": now.date().isoformat()})
        amount = await client.get("rankings", {
            "type": "MARKET_TRADING_AMOUNT", "marketCountry": "KR", "duration": "1d",
            "excludeInvestmentCaution": "true", "count": 100,
        })
        gainers = await client.get("rankings", {
            "type": "TOP_GAINERS", "marketCountry": "KR", "duration": "1d",
            "excludeInvestmentCaution": "true", "count": 100,
        })
        ranking = merge_candidate_rankings(amount, gainers, count)
        ranked = [row for row in ranking["rankings"] if isinstance(row, dict)
                  and isinstance(row.get("symbol"), str) and CODE.fullmatch(row["symbol"])]
        codes = [row["symbol"] for row in ranked]
        stocks = await client.get("stocks", {"symbols": ",".join(codes)}) if codes else []
        details = {stock["symbol"]: stock for stock in stocks}
        selected, candles, warnings = [], {}, {}
        for row in ranked:
            code = row["symbol"]
            stock = details.get(code, {})
            if (stock.get("currency") != "KRW" or stock.get("market") not in ("KOSPI", "KOSDAQ")
                    or stock.get("securityType") != "STOCK" or stock.get("isCommonShare") is not True
                    or stock.get("status") != "ACTIVE"
                    or (stock.get("koreanMarketDetail") or {}).get("krxTradingSuspended") is not False):
                continue
            warnings[code] = await client.get(f"stocks/{code}/warnings")
            if warnings[code]:
                continue
            candles[code] = await collect_daily_candles(client, code)
            selected.append(row)
            if len(selected) >= count:
                break
        filtered = {**ranking, "rankings": selected}
        return normalize_market_snapshot(filtered, stocks, candles, warnings, calendar,
                                         captured_at=datetime.now(KST).isoformat())
