"""US pre-open research: calendar, read-only prices, evidence checks and rendering."""

import asyncio
import hashlib
import json
import math
import time as monotime
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from backend.app.analysis_provider import SETTINGS as ANALYSIS_SETTINGS
from backend.app.briefing_ai import (
    BRIEFING_EFFORT,
    BRIEFING_MODEL,
    STRING,
    analyze_json,
    assessment_schema,
    object_schema,
)
from backend.app.briefing_policy import recommendation_allowed
from backend.app.broker_runtime import broker_session
from backend.app.config import Settings
from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import KST, instant, rating_text, safe_text
from backend.app.market import calendar
from backend.app.toss import TossClient
from backend.app.us_bank_sources import collect_bank_sources
from backend.app.us_macro_analysis import prepare_market_context, render_market_context
from backend.app.us_macro_sources import collect_macro_sources, market_originals
from backend.app.us_research_coverage import (
    fingerprint,
    link_articles,
    save_audit,
    screen_all,
    screening_deadline,
)
from backend.app.us_scoring import observation_grade
from backend.app.us_sec import collect_financials, collect_sec
from backend.app.us_security_registry import coverage_counts, research_exclusions, verified_securities
from backend.app.us_sources import SYMBOL, archived_articles, collect_us_news

NY = ZoneInfo("America/New_York")
MAX_US_PAGES = 48
NO_MARKET_POLICY_EVIDENCE = (
    "이번 브리핑의 공통 시장·정책 요약에 인용할 정책 당국 원문이 없습니다. "
    "종목별 공시·기업 발표 근거와는 별도입니다."
)
SCHEMA = object_schema(
    {
        "market_summary": STRING,
        "market_ids": {"type": "array", "items": STRING, "maxItems": 5},
        "stocks": {
            "type": "array",
            "maxItems": 10,
            "items": object_schema(
                {
                    "symbol": STRING,
                    "ids": {"type": "array", "minItems": 1, "maxItems": 4, "items": STRING},
                    "action": {"type": "string", "enum": ["우선 관찰", "관찰", "관망", "추천 제외"]},
                    "conclusion": STRING,
                    "impact": STRING,
                    "risk": STRING,
                    "invalidation": STRING,
                    "next_check": STRING,
                    "facts": {"type": "array", "minItems": 1, "maxItems": 4, "items": STRING},
                    "financial_read": STRING,
                    "priced_in": STRING,
                    "catalyst": assessment_schema(
                        ["confirmed", "conditional", "indirect", "none", "unknown"]
                    ),
                    "risk_assessment": assessment_schema(
                        ["limited", "moderate", "high", "critical", "unknown"]
                    ),
                }
            ),
        },
    }
)


def session_schedule(now):
    if now.tzinfo is None:
        raise ValueError("TIMEZONE_REQUIRED")
    day = now.astimezone(NY).date().isoformat()
    cal = calendar()
    if not cal.is_session(day):
        return {"date": day, "is_session": False}
    opening = cal.session_open(day).to_pydatetime()
    previous = cal.previous_session(day).date().isoformat()
    return {
        "date": day,
        "is_session": True,
        "previous_session": previous,
        "open_at": opening.isoformat(),
        "send_at": (opening - timedelta(minutes=30)).isoformat(),
        "prepare_at": (opening - timedelta(minutes=240)).isoformat(),
        "refresh_at": (opening - timedelta(minutes=120)).isoformat(),
    }


def phase(now, schedule):
    if not schedule["is_session"]:
        return "CLOSED"
    if instant(schedule["send_at"]) <= now < instant(schedule["send_at"]) + timedelta(minutes=20):
        return "SEND"
    if instant(schedule["refresh_at"]) <= now < instant(schedule["send_at"]) - timedelta(minutes=10):
        return "REFRESH"
    if instant(schedule["prepare_at"]) <= now < instant(schedule["refresh_at"]):
        return "PREPARE"
    return "IDLE"


def normalize_bars(page, expected, day):
    rows, seen = [], set()
    for r in page["candles"]:
        stamp = datetime.fromisoformat(r["timestamp"])
        if stamp.tzinfo is None or r.get("currency") != "USD":
            raise ValueError("US_BAR_BASIS_INVALID")
        # Daily bars use a vendor session-date label, not an instant to shift to NY.
        d = stamp.date().isoformat()
        if d >= day:
            continue
        if d in seen:
            raise ValueError("DUPLICATE_US_BAR")
        values = [float(r[k]) for k in ("openPrice", "highPrice", "lowPrice", "closePrice")]
        if any(isinstance(r[k], bool) for k in ("openPrice", "highPrice", "lowPrice", "closePrice")):
            raise ValueError("INVALID_US_PRICE")
        o, h, low, c = values
        if not all(math.isfinite(v) and v > 0 for v in values) or not low <= min(o, c) <= max(o, c) <= h:
            raise ValueError("INVALID_US_PRICE")
        volume = r.get("volume")
        if volume is not None:
            volume = float(volume)
            if not math.isfinite(volume) or volume < 0:
                raise ValueError("INVALID_US_VOLUME")
        rows.append({"date": d, "open": o, "high": h, "low": low, "close": c, "volume": volume})
        seen.add(d)
    rows.sort(key=lambda r: r["date"])
    if len(rows) < 26 or rows[-1]["date"] != expected:
        raise ValueError("US_PREVIOUS_SESSION_MISSING")
    return rows


def price_plan(raw, adjusted, expected, day):
    try:
        rows = normalize_bars(raw, expected, day)
        adj = normalize_bars(adjusted, expected, day)
        if rows != adj:
            raise ValueError("US_CORPORATE_ACTION_BASIS_DIFFERENCE")
        c = rows[-1]["close"]
        if c < 1:
            raise ValueError("US_SUBDOLLAR_PRICE_PLAN_EXCLUDED")
        sma = sum(r["close"] for r in rows[-20:]) / 20
        old = sum(r["close"] for r in rows[-25:-5]) / 20
        trs = [
            max(r["high"] - r["low"], abs(r["high"] - p["close"]), abs(r["low"] - p["close"]))
            for p, r in zip(rows, rows[1:])
        ]
        atr = sum(trs[-14:]) / 14
        low, high = math.ceil((sma - 0.25 * atr) * 100) / 100, math.floor((sma + 0.25 * atr) * 100) / 100
        stop = math.floor(min(min(r["low"] for r in rows[-10:]), low - 1.5 * atr) * 100) / 100
        target = max(r["high"] for r in rows[-20:])
        cap = math.floor((target + 2 * stop) / 3.015 * 100) / 100
        if atr <= 0 or low <= 0 or stop <= 0 or stop >= low:
            raise ValueError("US_INVALID_PRICE_LEVELS")
        upper = min(high, cap)
        status, reason = "CONDITIONAL", "구간 내 되돌림과 장중 지지 확인 후 검토 · 상한 위 추격 금지"
        if c < sma or sma <= old:
            status, reason = "WAIT", "20일 평균선 위 회복과 평균선 상승 확인 전 대기"
        elif upper < low or target <= upper:
            status, reason = "WAIT", "비용 가정 후 손익비 2를 만족하는 가격 구간이 없어 대기"
        elif (upper - stop) / upper > 0.08:
            status, reason = "WAIT", "손절까지 손실폭이 8%를 넘어 대기"
        return {
            "status": status,
            "reason": reason,
            "close": c,
            "basis_date": expected,
            "change_5d_pct": round((c / rows[-6]["close"] - 1) * 100, 2),
            "change_20d_pct": round((c / rows[-21]["close"] - 1) * 100, 2),
            "low": low,
            "high": upper if upper >= low else high,
            "stop": stop,
            "resistance": target,
            "sma20": sma,
            "sma20_five_sessions_ago": old,
            "atr14": atr,
            "sma20_distance_pct": (c / sma - 1) * 100,
            "entry_low": low,
            "entry_high": upper if upper >= low else high,
            "loss_to_stop_pct": ((upper if upper >= low else high) - stop)
            / (upper if upper >= low else high)
            * 100,
            "reward_risk_after_cost": (target - (upper if upper >= low else high) * 1.005)
            / ((upper if upper >= low else high) * 1.005 - stop),
            "mean_dollar_volume_20d": (
                sum(r["close"] * r["volume"] for r in rows[-20:]) / 20
                if all(r["volume"] is not None for r in rows[-20:])
                else None
            ),
            "currency": "USD",
            "executable": False,
        }
    except (ValueError, TypeError, KeyError, OverflowError, ZeroDivisionError):
        return {
            "status": "UNAVAILABLE",
            "reason": "완료 일봉·기업행사·가격 기준 확인 전 구간 계산 보류",
            "currency": "USD",
            "executable": False,
        }


async def collect_market(schedule, symbols=None, *, runtime=None):
    settings = Settings()
    if not settings.dry_run or settings.data_source != "toss":
        raise ValueError("READ_ONLY_CONFIGURATION_REQUIRED")
    async with broker_session(settings, runtime=runtime, client_factory=TossClient,
                              priority="foreground", operation_timeout=900) as client:
        broker_calendar = await client.calendar(schedule["date"])
        today = broker_calendar.get("today", {})
        regular = today.get("regularMarket") or {}
        if (
            today.get("date") != schedule["date"]
            or not regular.get("startTime")
            or instant(regular["startTime"]) != instant(schedule["open_at"])
        ):
            raise ValueError("US_CALENDAR_DISAGREEMENT")
        if symbols is None:
            rows = []
            for market in ("NASDAQ", "NYSE", "AMEX"):
                page = await client.get(
                    "stocks/all",
                    {
                        "market": market,
                        "status": "ACTIVE",
                        "securityType": "STOCK",
                        "commonShare": "true",
                    },
                )
                if not isinstance(page, list):
                    raise ValueError("US_UNIVERSE_INVALID")
                rows.extend({**r, "market": market} for r in page)
            return {
                r["symbol"]: r
                for r in rows
                if SYMBOL.fullmatch(r.get("symbol", ""))
                and r.get("securityType") == "STOCK"
                and r.get("isCommonShare") is True
            }
        result = {}
        for symbol in symbols:
            try:
                raw = await client.get(
                    "candles", {"symbol": symbol, "interval": "1d", "count": 60, "adjusted": "false"}
                )
                adjusted = await client.get(
                    "candles", {"symbol": symbol, "interval": "1d", "count": 60, "adjusted": "true"}
                )
                result[symbol] = {
                    "raw": raw,
                    "adjusted": adjusted,
                    "plan": price_plan(raw, adjusted, schedule["previous_session"], schedule["date"]),
                }
            except Exception:
                result[symbol] = {
                    "plan": {"status": "UNAVAILABLE", "reason": "시세 조회 실패 · 가격 판단 보류"}
                }
        return result


def evidence_grade(note, originals, plan, financials=None):
    for field, levels in [
        ("catalyst", {"confirmed", "conditional", "indirect", "none", "unknown"}),
        ("risk_assessment", {"limited", "moderate", "high", "critical", "unknown"}),
    ]:
        assessment = note[field]
        level, ref, quote = assessment["level"], assessment["reference"], assessment["excerpt"]
        if level not in levels:
            raise ValueError("US_ASSESSMENT_INVALID")
        if level != "unknown" and (
            ref not in note["ids"]
            or ref not in originals
            or not 10 <= len(quote) <= 250
            or quote not in originals[ref]["text"]
        ):
            raise ValueError("US_EVIDENCE_QUOTE_INVALID")
    return observation_grade(note, originals, plan, financials or {})


def compile_report(response, packets, policies, schedule, cutoff, coverage):
    by_symbol = {p["symbol"]: p for p in packets}
    originals = {a["id"]: a for a in policies if a.get("kind") == "policy"}
    market_ids = response["market_ids"]
    if any(i not in originals for i in market_ids) or len(set(market_ids)) != len(market_ids):
        raise ValueError("US_MARKET_REFERENCE_INVALID")
    if not isinstance(response["stocks"], list) or len(response["stocks"]) > 10:
        raise ValueError("US_STOCK_COUNT_INVALID")
    stocks, seen = [], set()
    for note in response["stocks"]:
        symbol = note["symbol"]
        if symbol not in by_symbol or symbol in seen:
            raise ValueError("US_UNKNOWN_OR_DUPLICATE_SYMBOL")
        seen.add(symbol)
        packet = by_symbol[symbol]
        allowed = {a["id"]: a for a in packet["originals"]}
        if (
            not note["ids"]
            or len(note["ids"]) > 4
            or len(set(note["ids"])) != len(note["ids"])
            or any(i not in allowed for i in note["ids"])
        ):
            raise ValueError("US_COMPANY_REFERENCE_INVALID")
        if note["action"] not in ("우선 관찰", "관찰", "관망", "추천 제외"):
            raise ValueError("US_ACTION_INVALID")
        for field in ("conclusion", "impact", "risk", "invalidation", "next_check"):
            if not isinstance(note[field], str) or not 1 <= len(note[field].strip()) <= 350:
                raise ValueError("US_ANALYSIS_TEXT_INVALID")
        grade = evidence_grade(note, allowed, packet["plan"], packet.get("financials", {}))
        if packet.get("omitted_originals"):
            if grade["stars"] is not None:
                grade["stars"] = min(grade["stars"], 3)
            grade["caps"].append("해당 회사 원문 일부 미검토 · 최대 3/5")
            grade["limit"] = " · ".join(grade["caps"])
        stocks.append({**note, "name": packet["name"], "plan": packet["plan"], "grade": grade})
    stocks.sort(key=lambda r: (-(r["grade"]["stars"] or 0), -r["grade"]["score"], r["symbol"]))
    return {
        "report_type": "US_RESEARCH_V1",
        "date": schedule["date"],
        "schedule": schedule,
        "information_cutoff": cutoff.isoformat(),
        "generated_at": datetime.now(KST).isoformat(),
        "market_summary": response["market_summary"]
        if market_ids
        else NO_MARKET_POLICY_EVIDENCE,
        "market_ids": market_ids,
        "stocks": stocks,
        "coverage": coverage,
    }


def render_report(report, now, symbol=None, *, allow_historical=False):
    if (
        report.get("report_type") != "US_RESEARCH_V1"
        or (report.get("date") != now.astimezone(NY).date().isoformat()
            and not (allow_historical and report.get("recovery")
                     and report.get("date", "") < now.astimezone(NY).date().isoformat()))
    ):
        return "오늘 미국 거래일의 해외 브리핑이 아직 준비되지 않았습니다."
    if not instant(report["information_cutoff"]) <= instant(report["generated_at"]) <= now:
        raise ValueError("US_REPORT_TIMESTAMPS_INVALID")
    code = symbol.strip().upper() if isinstance(symbol, str) else None
    rows = report["stocks"]
    if code:
        if not SYMBOL.fullmatch(code):
            return "미국 종목 티커를 입력해주세요. 예: AAPL"
        rows = [r for r in rows if r["symbol"] == code]
        if not rows:
            return f"{safe_text(code)}는 오늘 분석한 관찰 목록에 없습니다."
    else:
        rows = [r for r in rows if recommendation_allowed(r.get("grade", {}).get("stars"))]
    stamp = instant(report["information_cutoff"]).strftime("%m/%d %H:%M KST")
    coverage = report["coverage"]
    blocks = [
        f"## 🇺🇸 해외주식 브리핑 · {report['date']}\n-# 정보 마감 {stamp} · "
        + ("추가 분석 · 가격 구간은 분석 당시 일봉 기준 · 매수 전 현재가 확인"
           if report.get("followup") else
           "지연 복구 브리핑 · 가격 구간은 분석 당시 일봉 기준 · 매수 전 현재가 확인"
           if report.get("recovery") else "미국 정규장 전 관찰 자료"),
        render_market_context(report),
        f"검토 범위: 미국 보통주 목록 {coverage['universe_count']:,}개와 보관 원문 {coverage['original_count']}건 대조 → "
        f"후보 {coverage['candidate_count']}개 중 원문 조사 {coverage['reviewed_count']}개 · 표시 종목 {len(rows)}개\n"
        f"검토 기간: {coverage['start_date']}부터 정보 마감까지 · 주말·휴일 보관분 포함\n"
        + (
            "SEC 공시·기업 발표·뉴스·재무를 교차 검토합니다. 가치평가·가격의 외부 교차 확인은 별도입니다."
            if coverage.get("sec")
            else "기업 발표·연준 자료의 제한된 관찰입니다. SEC 공시·재무 확인은 미완료입니다."
        ),
    ]
    if not code:
        blocks.append("추천·관찰 목록은 **별 3개 이상**만 표시합니다. 별점 미정과 3개 미만은 제외합니다.")
    elif not recommendation_allowed(rows[0].get("grade", {}).get("stars")):
        blocks.append("**추천 목록 제외 · 별 3개 미만 또는 별점 미정입니다.**")
    if coverage.get("sec"):
        sec = coverage["sec"]
        blocks.append(
            f"SEC: 기간 내 대상 공시 {sec['filing_count']}건/{sec['company_count']}개사 · 원문 {sec['original_count']}건 · "
            f"선정 기업 재무 연결 {coverage.get('financial_count', 0)}개 · 원문 누락 {len(sec['failures'])}건 · 한도 제외 {sec['omitted_originals']}건"
        )
    if "audit_counts" in coverage:
        blocks.append(
            f"조사 대조: 심층 분석 {coverage['reviewed_count']}개 · 조사 대기 {coverage.get('pending_candidates', 0)}개 · "
            f"종목 신원 미확인 {coverage.get('unmapped_symbols', 0)}개 · 종목 연결 미확인 원문 {coverage.get('unlinked_articles', 0)}건\n"
            "브리핑에는 분석 종목 중 최대 10개를 표시합니다. 미처리 자료는 제외 판정하지 않고 조사 대기로 표시합니다."
        )
    if coverage.get("collection", {}).get("incomplete"):
        blocks.append("일부 뉴스 수집이 시간 내 끝나지 않아 확보된 원문을 기준으로 분석했습니다.")
    if report.get("followup"):
        if report["followup_new_count"]:
            blocks.append(
                f"**앞서 보낸 브리핑 이후 {report['followup_new_count']}개 종목을 더 심층 분석했습니다. "
                f"이번에는 새 분석 {report['followup_new_shown']}개와 기존 분석 중 요약 미표시 "
                f"{len(rows) - report['followup_new_shown']}개를 추가로 전합니다.**"
            )
        else:
            blocks.append(
                f"**이번 메시지는 앞서 심층 분석했지만 요약에 담지 못한 "
                f"{report['followup_prior_count']}개 중 {len(rows)}개를 추가로 전합니다.**"
            )
    if any(f.get("stage") == "archive" for f in coverage.get("collection", {}).get("failures", [])):
        blocks.append("검증에 실패한 보관 원문은 분석에서 제외했습니다.")
    if not rows:
        blocks.append(
            "**종목 분석 미완료 · 정상 브리핑이 아닙니다.**"
            if not coverage.get("reviewed_count") and (coverage.get("pending_candidates") or coverage.get("source_incomplete"))
            else "**분석 완료 종목 중 별 3개 이상 조건을 충족한 종목이 없습니다.**"
        )
        if coverage.get("reviewed_count") and coverage.get("pending_candidates"):
            blocks.append("나머지 종목은 조사 중이며, 분석을 마친 뒤 같은 별점 기준으로 확인합니다.")
    elif coverage.get("pending_candidates"):
        blocks.append("**분석 완료분 우선 제공 · 나머지 종목은 조사 대기이며 제외 판정이 아닙니다.**")
    for r in rows:
        grade, p = r["grade"], r["plan"]
        stars = (
            rating_text({"rating": grade["stars"], "score": grade["score"], "observation_score": True})
            if grade["stars"] is not None and grade["stars"] > 0
            else "⚪ 별점 미정 · 평가자료 미완성"
            if grade["stars"] is None
            else "⚪ 관찰 제외 · 0/5"
        )
        block = f"### {safe_text(r['name'], 50)} · {r['symbol']}\n**{stars}**\n**{r['action']}**\n"
        if p.get("close"):
            block += (
                f"전일 종가 **${p['close']:,.2f}** ({p['basis_date']}) · 5일 {p['change_5d_pct']:+.1f}%\n"
            )
        block += f"- **판단:** {safe_text(r['conclusion'], 350)}\n"
        if r.get("facts"):
            block += "- **확인 사실:** " + " / ".join(safe_text(f, 220) for f in r["facts"][:2]) + "\n"
        block += f"- **실적 영향:** {safe_text(r['impact'], 250)}\n"
        if r.get("financial_read"):
            block += f"- **재무:** {safe_text(r['financial_read'], 280)}\n"
        if r.get("priced_in"):
            block += f"- **선반영:** {safe_text(r['priced_in'], 200)}\n"
        block += f"- **주의:** {safe_text(r['risk'], 250)}\n"
        if p.get("low"):
            block += (
                f"- **조건부 구간:** ${p['low']:,.2f}–${p['high']:,.2f} · 손절 참고 ${p['stop']:,.2f} "
                f"· 과거 저항 ${p['resistance']:,.2f}\n"
            )
        block += f"- **가격 조건:** {safe_text(p['reason'], 180)}\n"
        if r["action"] in ("관망", "추천 제외"):
            block += "- **지금 판단:** 사업 재료·위험 확인 전 진입 검토 보류\n"
        block += f"- **철회 조건:** {safe_text(r['invalidation'], 180)}\n- **다음 확인:** {safe_text(r['next_check'], 150)}\n"
        if code and grade.get("items"):
            block += "\n### ⭐ 별점 계산\n" + "\n".join(
                f"- {i['name']}: {i['score']}/{i['max']} · {safe_text(i['reason'], 160) if i['known'] else '자료 미확인'}"
                for i in grade["items"]
            )
            block += "\n" + safe_text(grade.get("limit", ""), 300)
        if code:
            block += (
                f"- **사업 영향:** {safe_text(r['impact'], 350)}\n"
                f"- **철회 조건:** {safe_text(r['invalidation'], 350)}\n"
                f"- **다음 확인:** {safe_text(r['next_check'], 350)}\n"
            )
        blocks.append(block)
    blocks.append(
        "-# 별점은 국내와 같은 배점의 관찰 우선순위이며 자료 충족도·위험에 따라 상한을 적용합니다. 가격은 달러 기준 전일 일봉의 시험용 조건이며 적정가·현재 호가가 아닙니다. "
        "왕복 비용 0.5%·손익비 2·손실폭 8%는 성과 미검증 가정입니다. 기업 발표는 독립 검증이 필요하며 전체 시장 뉴스·공시를 모두 읽은 결과가 아닙니다."
    )
    if report.get("testing"):
        blocks.insert(0, "**연결 시험 · 정규 장전 분석과 구분**")
    return "\n\n".join(blocks)


def split_us_markdown(content, limit=1900):
    """Keep sections together when possible, split long sections at line boundaries."""

    def units(text):
        return len(text.encode("utf-16-le")) // 2

    segments = []
    for block in content.split("\n\n"):
        if units(block) <= limit:
            segments.append(block)
            continue
        current = ""
        for line in block.split("\n"):
            # Renderer fields are bounded, but handle a long unbroken line losslessly too.
            pieces, piece, size = [], "", 0
            for char in line:
                width = 2 if ord(char) > 0xFFFF else 1
                if size + width > limit:
                    pieces.append(piece)
                    piece, size = "", 0
                piece += char
                size += width
            pieces.append(piece)
            for part in pieces:
                candidate = current + ("\n" if current else "") + part
                if units(candidate) > limit:
                    segments.append(current)
                    current = part
                else:
                    current = candidate
        if current:
            segments.append(current)
    pages, current = [], ""
    for segment in segments:
        candidate = current + ("\n\n" if current else "") + segment
        if units(candidate) > limit:
            pages.append(current)
            current = segment
        else:
            current = candidate
    if current:
        pages.append(current)
    return pages


def artifact_for(report):
    pages = split_us_markdown(render_report(report, datetime.now(KST), allow_historical=True))
    if len(pages) > MAX_US_PAGES:
        raise ValueError("US_TOO_MANY_PAGES")
    return {
        "date": report["date"],
        "status": "READY",
        "report": report,
        "pages": pages,
        "information_cutoff": report["information_cutoff"],
        "generated_at": report["generated_at"],
        "content_sha256": hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode()).hexdigest(),
    }


def original_excerpt(article, limit=4000):
    """Bounded discovery excerpts with explicit omitted text, never called full review."""
    text = article["text"]
    if len(text) <= limit:
        return text
    # Corporate event item headings usually follow SEC cover pages.
    import re

    matches = list(
        re.finditer(r"\bItem\s+(?:1\.01|1\.02|2\.02|2\.01|3\.01|3\.02|5\.02|7\.01|8\.01)\b", text, re.I)
    )
    if article["kind"] == "sec_filing" and matches:
        parts = [text[m.start() : m.start() + 1200] for m in matches[:3]]
        return "\n[…]\n".join(parts)[:limit]
    return text[:limit]


def analysis_original(article, limit=30000):
    if len(article["text"]) <= limit:
        return article
    # Include all retained discovery windows and the tail; disclose omission.
    middle = min(4000, limit // 2)
    half = (limit - middle - 20) // 2
    text = (
        article["text"][:half]
        + "\n[…]\n"
        + original_excerpt(article, middle)
        + "\n[…]\n"
        + article["text"][-half:]
    )
    return {
        **article,
        "text": text,
        "truncated": True,
        "analysis_excerpt": True,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }


def select_market_originals(articles, limit=5):
    """Never let market commentary crowd out available policy originals."""
    primary = sorted(
        (a for a in articles if a["kind"] == "policy"),
        key=lambda a: a["published_at"], reverse=True,
    )
    commentary = sorted(
        (a for a in articles if a["kind"] == "news"),
        key=lambda a: a["published_at"], reverse=True,
    )
    return (primary + commentary)[:limit]


async def prepare_us(root, work, *, now=None, recovery=False, schedule_override=None, runtime=None):
    broker_options = {"runtime": runtime} if runtime is not None else {}
    now = now or datetime.now(KST)
    schedule = schedule_override or session_schedule(now)
    if not schedule["is_session"]:
        raise ValueError("US_MARKET_CLOSED")
    available = 1000 if recovery else (instant(schedule["send_at"]) - now).total_seconds() - 45
    deadline = monotime.monotonic() + max(0, min(1000, available))
    day_dir = root / "data/briefings/us" / schedule["date"]
    cache = day_dir / "research-cache"
    audit_path = day_dir / "coverage-audit.json"
    initial_state = {"status": "COLLECTING", "started_at": now.isoformat(), "recovery": recovery}
    write_private_json(work / "state.json", initial_state)
    write_private_json(root / "data/briefings/us/latest-state.json", initial_state)
    universe = await collect_market(schedule, **broker_options)
    verified = verified_securities(universe, now)
    exclusions = research_exclusions(universe, verified)
    ineligible = set(exclusions)
    write_private_json(root / "data/briefings/us/universe.json", universe)
    save_audit(
        audit_path,
        {
            "date": schedule["date"],
            "phase": "COLLECTING",
            "errors": [],
            "stocks": {
                symbol: {
                    "name": row.get("name", symbol),
                    "status": "VERIFIED_EXCLUDED" if symbol in ineligible else "COLLECTION_PENDING",
                    "sec_mapped": None,
                    "security_verification": verified.get(symbol, {}),
                    "research_exclusion": exclusions.get(symbol),
                    "original_ids": [],
                }
                for symbol, row in universe.items()
            },
        },
    )
    start = datetime.combine(datetime.fromisoformat(schedule["previous_session"]).date(), time.min, NY)
    macro_coverage = await collect_macro_sources(root)
    write_private_json(work / "macro-coverage.json", macro_coverage)
    try:
        collection = await asyncio.wait_for(collect_us_news(root), timeout=240)
    except TimeoutError:
        collection = {
            "feed_count": 0,
            "original_count": 0,
            "incomplete": True,
            "failures": [{"stage": "collection", "reason": "TIMEOUT"}],
            "omitted": None,
        }
    cutoff_limit = datetime.combine(datetime.fromisoformat(schedule["date"]).date(), time.max, NY).astimezone(KST)
    cutoff = min(datetime.now(KST), cutoff_limit) if recovery else datetime.now(KST)
    try:
        bank_articles, bank_coverage = await asyncio.wait_for(
            collect_bank_sources(root, universe, start, cutoff), timeout=120
        )
    except TimeoutError:
        bank_articles, bank_coverage = [], {
            "pending_symbols": [s for s, item in verified.items() if item["status"] == "BANK_REGULATOR"],
            "failures": [{"stage": "bank_sources", "error": "TIMEOUT"}],
        }
    sec_articles, mapping, sec_coverage = await collect_sec(root, universe, start, cutoff)
    write_private_json(work / "sec-coverage.json", sec_coverage)
    cutoff = min(datetime.now(KST), cutoff_limit) if recovery else datetime.now(KST)
    articles = archived_articles(root, start, cutoff, failures=collection["failures"]) + sec_articles + bank_articles
    articles = list({a["id"]: a for a in articles}.values())
    try:
        names = read_json(root / "data/briefings/us/sec/company-names.json")
    except (OSError, ValueError):
        names = {}
    articles, unlinked = link_articles(articles, universe, mapping, names)
    candidates = {}
    for article in articles:
        for symbol in article["symbols"]:
            if symbol in universe and symbol not in ineligible:
                candidates.setdefault(symbol, []).append(article)
    for rows in candidates.values():
        rows.sort(key=lambda a: (a["kind"] == "sec_filing", a["published_at"]), reverse=True)
    mapped = {s for ss in mapping.values() for s in ss}
    pending_sources = set(sec_coverage.get("pending_symbols", [])) | set(bank_coverage.get("pending_symbols", []))
    audit = {
        "date": schedule["date"],
        "updated_at": cutoff.isoformat(),
        "errors": [],
        "source_coverage": sec_coverage,
        "news_coverage": collection,
        "bank_coverage": bank_coverage,
        "unlinked_articles": unlinked,
        "stocks": {
            symbol: {
                "name": row.get("name", symbol),
                "sec_mapped": symbol in mapped,
                "security_verification": verified.get(symbol, {}),
                "research_exclusion": exclusions.get(symbol),
                "source_pending": symbol in pending_sources,
                "status": "VERIFIED_EXCLUDED"
                if symbol in ineligible
                else "SCREEN_PENDING"
                if symbol in candidates
                else "SOURCE_PENDING"
                if symbol in pending_sources
                else "MAPPING_PENDING"
                if symbol not in mapped and symbol not in verified
                else "BANK_REGULATOR"
                if verified.get(symbol, {}).get("status") == "BANK_REGULATOR"
                else "NO_LINKED_MATERIAL",
                "original_ids": [a["id"] for a in candidates.get(symbol, [])],
            }
            for symbol, row in universe.items()
        },
    }
    save_audit(audit_path, audit)
    leads = [
        {
            "symbol": symbol,
            "name": universe[symbol].get("name", symbol),
            "market": universe[symbol].get("market"),
            "originals": [
                {
                    "id": a["id"],
                    "title": a["title"],
                    "kind": a["kind"],
                    "text": original_excerpt(a),
                    "sha256": a.get("sha256", fingerprint(a["text"])),
                    "excerpt_only": len(a["text"]) > 4000,
                }
                for a in rows
            ],
        }
        for symbol, rows in sorted(candidates.items())
    ]
    write_private_json(
        work / "discovery.json",
        {
            "leads": leads,
            "collection": collection,
            "sec": sec_coverage,
            "universe_count": len(universe),
            "candidate_count": len(candidates),
        },
    )
    instructions = root / "deploy/us-briefing-ai-instructions.md"
    policies = market_originals(root, start, cutoff)
    market_context = await prepare_market_context(
        policies, cache, analyze_json, instructions,
        budget=min(180, max(0, deadline - monotime.monotonic() - 60)),
    )
    write_private_json(work / "market-analysis.json", market_context)
    analyzing_state = {"status": "ANALYZING", "information_cutoff": cutoff.isoformat(), "recovery": recovery}
    write_private_json(work / "state.json", analyzing_state)
    write_private_json(root / "data/briefings/us/latest-state.json", analyzing_state)
    selected = await screen_all(
        leads, cache, analyze_json, instructions,
        screening_deadline(deadline, resume=recovery), audit, audit_path=audit_path
    )
    # Most recent source first; this changes processing order, never drops pending candidates.
    selected.sort(key=lambda s: max(a['published_at'] for a in candidates[s]), reverse=True)
    save_audit(audit_path, audit)
    write_private_json(
        work / "selection.json",
        {
            "symbols": selected,
            "screened_candidates": sum(
                r.get("screen_done_units", 0) == r.get("screen_total_units", -1)
                for r in audit["stocks"].values()
            ),
        },
    )
    completed, packets_all, responses = [], [], []
    pending = []
    for symbol in selected:
        key = fingerprint(
            {"version": 2, "analysis_profile": ANALYSIS_SETTINGS.profile, "analysis_model": BRIEFING_MODEL, "analysis_effort": BRIEFING_EFFORT,
             "date": schedule["date"], "symbol": symbol, "originals": candidates[symbol]}
        )
        try:
            saved = read_json(cache / ("analysis-" + key + ".json"))
            checked = compile_report(saved["response"], [saved["packet"]], [], schedule, cutoff, {})
            if len(checked["stocks"]) != 1 or checked["stocks"][0]["symbol"] != symbol:
                raise ValueError("US_ANALYSIS_CACHE_INVALID")
            completed.extend(checked["stocks"])
            packets_all.append(saved["packet"])
            audit["stocks"][symbol].update(status="ANALYZED", analysis_cache="analysis-" + key + ".json")
        except (OSError, ValueError, KeyError, TypeError):
            pending.append((symbol, key))
    for offset in range(0, len(pending), 2):
        if deadline - monotime.monotonic() < 60:
            break
        batch = pending[offset : offset + 2]
        symbols = [symbol for symbol, _ in batch]
        try:
            try:
                prices = await asyncio.wait_for(
                    collect_market(schedule, symbols, **broker_options), min(90, max(1, deadline - monotime.monotonic() - 90))
                )
            except (TimeoutError, OSError, ValueError):
                prices = {s: {"plan": {"status": "UNAVAILABLE", "reason": "시세 조회 지연 · 가격 판단 보류"}} for s in symbols}
                audit["errors"].append({"stage": "prices", "symbols": symbols, "error_type": "SOURCE_UNAVAILABLE"})
            try:
                financials = await asyncio.wait_for(
                    collect_financials(root, symbols, mapping, datetime.now(KST)),
                    min(90, max(1, deadline - monotime.monotonic() - 90)),
                )
            except (TimeoutError, OSError, ValueError):
                financials = {s: {"metrics": {}, "error": "SOURCE_UNAVAILABLE"} for s in symbols}
                audit["errors"].append({"stage": "financials", "symbols": symbols, "error_type": "SOURCE_UNAVAILABLE"})
            packets = []
            for symbol in symbols:
                chosen = candidates[symbol]
                packets.append(
                    {
                        "symbol": symbol,
                        "name": universe[symbol].get("name", symbol),
                        "originals": [analysis_original(a, max(500, 16000 // len(chosen))) for a in chosen],
                        "plan": prices[symbol]["plan"],
                        "financials": financials.get(symbol, {}),
                        "omitted_originals": 0,
                    }
                )
            response = await asyncio.wait_for(
                analyze_json(
                    "모든 packets 종목을 정확히 한 번씩 분석하라. 상위 종목 수 제한으로 제외하지 마라. "
                    "원문 근거가 부족하거나 악재면 stocks에 그대로 넣고 관망 또는 추천 제외와 이유를 작성하라. "
                    "회사별 사실, 사업·실적 영향, 재무 수치와 기간, 선반영, 구체적 위험, 철회 조건, 다음 확인을 한국어로 쓴다. "
                    "문자열은 350자 이하. ids는 해당 회사 원문에서 실제 사용한 ID 최대 4개, "
                    "시장 요약은 별도로 완료하므로 market_ids는 빈 배열, market_summary는 '별도 분석'으로 쓴다. "
                    "catalyst와 risk_assessment는 해당 원문 연속 구절 "
                    "10~250자를 excerpt로 쓰고 실제 ID를 reference로 쓴다. 근거 부족은 unknown과 빈 reference/excerpt. "
                    "분기·누적·연간 혼합과 없는 재무 수치 생성 금지. 별점·가격은 만들지 마라. "
                    "발췌·자료 누락은 한계에 반영하라.\n"
                    + json.dumps(
                        {"packets": packets, "information_cutoff": cutoff.isoformat()},
                        ensure_ascii=False,
                    ),
                    SCHEMA,
                    instructions=instructions,
                ),
                timeout=max(1, min(180, deadline - monotime.monotonic() - 20)),
            )
            write_private_json(work / f"batch-{offset}-response.json", response)
            if len(response["stocks"]) != len(symbols) or {r["symbol"] for r in response["stocks"]} != set(
                symbols
            ):
                raise ValueError("US_ANALYSIS_SYMBOLS_INCOMPLETE")
            checked = compile_report(response, packets, [], schedule, cutoff, {})
            completed.extend(checked["stocks"])
            responses.append(response)
            packets_all.extend(packets)
            by_symbol = {p["symbol"]: p for p in packets}
            for symbol, key in batch:
                single = {
                    "stocks": [r for r in response["stocks"] if r["symbol"] == symbol],
                    "market_summary": "",
                    "market_ids": [],
                }
                write_private_json(
                    cache / ("analysis-" + key + ".json"),
                    {
                        "packet": by_symbol[symbol],
                        "response": single,
                        "analysis_profile": ANALYSIS_SETTINGS.profile, "analysis_model": BRIEFING_MODEL,
                        "analysis_effort": BRIEFING_EFFORT,
                        "date": schedule["date"],
                        "information_cutoff": cutoff.isoformat(),
                        "generated_at": datetime.now(KST).isoformat(),
                    },
                )
                audit["stocks"][symbol].update(status="ANALYZED", analysis_cache="analysis-" + key + ".json")
        except (ValueError, TypeError, KeyError, TimeoutError, OSError) as exc:
            audit["errors"].append(
                {"stage": "analysis", "symbols": symbols, "error_type": type(exc).__name__,
                 "reason": str(exc) if str(exc).startswith(("US_", "AI_")) and len(str(exc)) < 100 else type(exc).__name__}
            )
        save_audit(audit_path, audit)
    completed.sort(key=lambda r: (-(r["grade"]["stars"] or 0), -r["grade"]["score"], r["symbol"]))
    featured = [r for r in completed if recommendation_allowed(r["grade"]["stars"])][:10]
    for row in completed:
        audit["stocks"][row["symbol"]]["status"] = "FEATURED" if row in featured else "ANALYZED_NOT_FEATURED"
        if not recommendation_allowed(row["grade"]["stars"]):
            audit["stocks"][row["symbol"]]["not_featured_reason"] = "BELOW_MINIMUM_STARS_OR_UNRATED"
    save_audit(audit_path, audit)
    pending_count = sum(
        r["status"] in ("SCREEN_PENDING", "RESEARCH_PENDING") for r in audit["stocks"].values()
    )
    # Units still unscreened remain outstanding even when another unit qualified the same company.
    pending_count += sum(
        r["status"] in ("FEATURED", "ANALYZED_NOT_FEATURED")
        and r.get("screen_done_units", 0) < r.get("screen_total_units", 0)
        for r in audit["stocks"].values()
    )
    write_private_json(
        work / "inputs.json",
        {
            "packets": packets_all,
            "policies": policies,
            "schedule": schedule,
            "information_cutoff": cutoff.isoformat(),
        },
    )
    write_private_json(work / "analysis.json", {"batches": responses, "all_stocks": completed})
    report = {
        "report_type": "US_RESEARCH_V1",
        "recovery": recovery,
        "date": schedule["date"],
        "schedule": schedule,
        "information_cutoff": cutoff.isoformat(),
        "generated_at": datetime.now(KST).isoformat(),
        **market_context,
        "stocks": featured,
        "coverage": {
            "universe_count": len(universe),
            "original_count": len(articles),
            "candidate_count": len(candidates),
            "reviewed_count": len(completed),
            "analyzed_symbols": sorted(r["symbol"] for r in completed),
            "start_date": schedule["previous_session"],
            "omitted_candidates": pending_count,
            "pending_candidates": pending_count,
            "source_incomplete": bool(
                sec_coverage.get("omitted_originals")
                or collection.get("omitted")
                or collection.get("incomplete")
                or bank_coverage.get("pending_symbols")
                or not sec_coverage.get("current_feed_complete", True)
                or any(
                    f.get("stage") in ("daily_index", "current_feed", "feed")
                    for f in sec_coverage.get("failures", []) + collection.get("failures", [])
                )
            ),
            "audit_counts": audit["counts"],
            "unmapped_symbols": len(set(universe) - mapped - set(verified)),
            "security_counts": coverage_counts(audit["stocks"]),
            "unlinked_articles": len(unlinked),
            "collection": collection,
            "macro": {**macro_coverage, "selected_count": len(policies),
                      "new_count": sum(a["evidence_period"] == "NEW" for a in policies),
                      "background_count": sum(a["evidence_period"] == "BACKGROUND" for a in policies)},
            "sec": sec_coverage,
            "banks": bank_coverage,
            "financial_count": sum(bool(p.get("financials", {}).get("metrics")) for p in packets_all),
        },
    }
    return artifact_for(report)


def briefing_text(directory, now, symbol=None):
    path = directory / "us-briefing.json"
    code = symbol.strip().upper() if isinstance(symbol, str) else None
    if code and SYMBOL.fullmatch(code):
        day = now.astimezone(NY).date().isoformat()
        day_dir = directory.parent / "briefings/us" / day
        try:
            audit = read_json(day_dir / "coverage-audit.json", limit=20_000_000)
            row = audit["stocks"].get(code, {})
            if row and row["status"] == "ANALYZED_NOT_FEATURED":
                cache_name = row["analysis_cache"]
                import re

                if not re.fullmatch(r"analysis-[a-f0-9]{64}\.json", cache_name):
                    raise ValueError("US_CACHE_PATH_INVALID")
                cached = read_json(day_dir / "research-cache" / cache_name)
                if cached.get("date") != day:
                    raise ValueError("US_STALE_ANALYSIS_CACHE")
                report = compile_report(
                    cached["response"],
                    [cached["packet"]],
                    [],
                    session_schedule(now),
                    instant(cached["information_cutoff"]),
                    {
                        "universe_count": len(audit["stocks"]),
                        "original_count": len(row["original_ids"]),
                        "candidate_count": 1,
                        "reviewed_count": 1,
                        "start_date": day,
                    },
                )
                report["generated_at"] = cached["generated_at"]
                return "**추가 분석 종목 · 요약 브리핑 미표시**\n\n" + render_report(report, now, code)
            statuses = {
                "VERIFIED_EXCLUDED": "상장 상태·주식 종류 확인 결과: " + (row.get("research_exclusion") or row.get("security_verification", {}).get("reason", "")),
                "BANK_REGULATOR": "공시 기관 확인 완료: " + row.get("security_verification", {}).get("reason", ""),
                "SCREEN_PENDING": "수집된 원문의 사전 검토를 기다리고 있습니다.",
                "RESEARCH_PENDING": "심층 조사를 기다리고 있습니다. 제외 판정된 종목이 아닙니다.",
                "SOURCE_PENDING": "공시 원문 수집을 재시도 중입니다.",
                "MAPPING_PENDING": "SEC 종목 연결이 미확인 상태입니다. 재료가 없다고 판단한 것이 아닙니다.",
                "NO_LINKED_MATERIAL": "현재 수집한 자료에서 연결된 원문이 없습니다. 모든 시장 자료를 확인했다는 뜻은 아닙니다.",
                "SCREENED_EXCLUDED": "원문 사전 검토 후 추가 조사 대상에서 제외했습니다.",
            }
            if row and row["status"] in statuses:
                reasons = list(
                    dict.fromkeys(d["reason"] for d in row.get("decisions", []) if d["decision"] == "EXCLUDE")
                )
                return f"**{safe_text(row['name'])} · {code}**\n{statuses[row['status']]}" + (
                    "\n검토 이유: " + " / ".join(safe_text(r, 180) for r in reasons[:3]) if reasons else ""
                ) + "".join("\n확인 근거: " + url for url in row.get("security_verification", {}).get("sources", [])[:2])
        except (OSError, ValueError, TypeError, KeyError):
            pass
    if not path.exists():
        return "오늘의 해외주식 브리핑을 준비 중입니다. 미국 정규장 시작 30분 전에 자동 발송합니다."
    try:
        return render_report(read_json(path), now, symbol)
    except (ValueError, KeyError, TypeError, OSError):
        return "해외 브리핑 자료 확인이 필요합니다. 이전 자료를 오늘 분석으로 표시하지 않습니다."
