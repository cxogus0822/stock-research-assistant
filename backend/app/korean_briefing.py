"""Offline, read-only preparation for a Korean morning stock briefing.

Input is an explicitly sourced daily-close snapshot. No broker, order, message,
AI, or scheduler code is imported here. A technical screen is not a star rating.
"""

import hashlib
import json
import math
import re
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
CODE = re.compile(r"[0-9A-Z]{6}\Z")
SOURCE = re.compile(r"https://[^\s]+\Z")


def _day(value):
    if not isinstance(value, str):
        raise ValueError("INVALID_DATE")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("INVALID_DATE") from None


def _positive(value):
    if isinstance(value, bool):
        raise ValueError("INVALID_CLOSE")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("INVALID_CLOSE") from None
    if not math.isfinite(result) or result <= 0:
        raise ValueError("INVALID_CLOSE")
    return result


def _recent_events(snapshot, briefing_day, captured_dt, codes):
    """Track supplied links as leads; URL shape alone does not verify a claim."""
    events = snapshot.get("events", [])
    if not isinstance(events, list) or len(events) > 100:
        raise ValueError("INVALID_EVENTS")
    by_code = {code: [] for code in codes}
    for item in events:
        if not isinstance(item, dict) or item.get("code") not in by_code:
            raise ValueError("INVALID_EVENT")
        if item.get("tone") not in ("positive", "negative", "mixed", "neutral"):
            raise ValueError("INVALID_EVENT")
        if not isinstance(item.get("url"), str) or not SOURCE.fullmatch(item["url"]):
            raise ValueError("INVALID_EVENT")
        if not isinstance(item.get("title"), str) or not 1 <= len(item["title"].strip()) <= 160:
            raise ValueError("INVALID_EVENT")
        try:
            published = datetime.fromisoformat(item["published_at"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("INVALID_EVENT") from None
        if (published.tzinfo is None or published > captured_dt
                or published.astimezone(KST).date() > briefing_day):
            raise ValueError("INVALID_EVENT")
        age = (briefing_day - published.astimezone(KST).date()).days
        by_code[item["code"]].append({"title": item["title"].strip(), "tone": item["tone"],
                                       "url": item["url"], "published_at": published.isoformat(),
                                       "recent": age <= 14, "verification": "원문 내용 미확인"})
    return by_code


def assess_snapshot(snapshot, *, as_of):
    """Use only completed sessions before the KST briefing date.

    The caller supplies the source's adjustment policy. Missing provenance or
    corporate/news/risk checks always leaves the overall rating on hold.
    """
    briefing_day = _day(as_of)
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
        raise ValueError("INVALID_SNAPSHOT")
    source = snapshot.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("name"), str) or not source["name"].strip():
        raise ValueError("SOURCE_REQUIRED")
    if not isinstance(source.get("url"), str) or not SOURCE.fullmatch(source["url"]):
        raise ValueError("SOURCE_REQUIRED")
    captured = snapshot.get("captured_at")
    try:
        captured_dt = datetime.fromisoformat(captured) if isinstance(captured, str) else None
    except ValueError:
        captured_dt = None
    if captured_dt is None or captured_dt.tzinfo is None:
        raise ValueError("CAPTURE_TIME_REQUIRED")
    if captured_dt.astimezone(KST).date() > briefing_day:
        raise ValueError("FUTURE_CAPTURE")
    decision_at = datetime.combine(briefing_day, time(8, 30), KST)
    observed_times = [captured_dt]
    ranking_times = snapshot.get("ranking_at_by_type") or {}
    if not isinstance(ranking_times, dict):
        raise ValueError("INVALID_RANKING_TIME")
    for value in (snapshot.get("ranking_at"), *ranking_times.values()):
        if value is None:
            continue
        try:
            stamp = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            raise ValueError("INVALID_RANKING_TIME") from None
        if stamp.tzinfo is None:
            raise ValueError("INVALID_RANKING_TIME")
        observed_times.append(stamp)
    available_by_decision = all(stamp <= decision_at for stamp in observed_times)
    adjustment = snapshot.get("price_basis")
    if adjustment not in ("adjusted", "unadjusted"):
        raise ValueError("PRICE_BASIS_REQUIRED")
    instruments = snapshot.get("instruments")
    if not isinstance(instruments, list) or not 1 <= len(instruments) <= 100:
        raise ValueError("INVALID_INSTRUMENTS")

    results, seen_codes = [], set()
    for instrument in instruments:
        if not isinstance(instrument, dict):
            raise ValueError("INVALID_INSTRUMENT")
        code, name, bars = instrument.get("code"), instrument.get("name"), instrument.get("bars")
        if not isinstance(code, str) or not CODE.fullmatch(code) or code in seen_codes:
            raise ValueError("INVALID_CODE")
        seen_codes.add(code)
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("INVALID_NAME")
        if not isinstance(bars, list) or len(bars) > 500:
            raise ValueError("INVALID_BARS")
        parsed, seen_days = [], set()
        for bar in bars:
            if not isinstance(bar, dict) or bar.get("price_basis", adjustment) != adjustment:
                raise ValueError("MIXED_PRICE_BASIS")
            day = _day(bar.get("date"))
            if day in seen_days:
                raise ValueError("DUPLICATE_SESSION")
            seen_days.add(day)
            close = _positive(bar.get("close"))
            if day < briefing_day:
                parsed.append((day, close))
        parsed.sort()
        basis_day = parsed[-1][0] if parsed else None
        common = {"code": code, "name": name.strip(), "basis_date": basis_day.isoformat() if basis_day else None,
                  "rating": None, "rating_status": "평가 보류"}
        if len(parsed) < 61 or (briefing_day - basis_day).days > 7:
            results.append({**common, "technical_status": "자료 부족 또는 오래됨", "sessions": len(parsed)})
            continue
        closes = [close for _, close in parsed]
        sma20 = sum(closes[-20:]) / 20
        sma60 = sum(closes[-60:]) / 60
        previous20 = sum(closes[-21:-1]) / 20
        previous60 = sum(closes[-61:-1]) / 60
        close = closes[-1]
        one_day_return = round((close / closes[-2] - 1) * 100, 2)
        five_session_return = round((close / closes[-6] - 1) * 100, 2)
        # Jang (2017) studied the middle six months of the prior year in Korea.
        # This is a descriptive measurement, not a calibrated trading signal.
        intermediate_momentum = round((closes[-127] / closes[-253] - 1) * 100, 2) if len(closes) >= 253 else None
        results.append({**common, "technical_status": "계산 완료", "sessions": len(parsed),
                        "close": close, "sma20": round(sma20, 4), "sma60": round(sma60, 4),
                        "intermediate_12_to_6m_return_pct": intermediate_momentum,
                        "recent_1_session_return_pct": one_day_return,
                        "recent_5_session_return_pct": five_session_return,
                        "sma20_one_day_rising": sma20 > previous20,
                        "sma60_one_day_rising": sma60 > previous60,
                        "close_above_sma20": close > sma20,
                        "sma20_above_sma60": sma20 > sma60,
                        "sma20_distance_pct": round((close / sma20 - 1) * 100, 2)})
    by_code = _recent_events(snapshot, briefing_day, captured_dt, seen_codes)
    for row in results:
        row["event_leads"] = by_code[row["code"]]
        row["recent_negative_lead"] = any(
            event["recent"] and event["tone"] in ("negative", "mixed")
            for event in row["event_leads"])
    listings = []
    for evidence in snapshot.get("market_evidence") or []:
        if not isinstance(evidence, dict) or evidence.get("code") not in seen_codes:
            continue
        try:
            listed = _day(evidence.get("list_date"))
        except ValueError:
            continue
        if 0 <= (briefing_day - listed).days <= 7:
            listings.append(evidence["code"])
    diagnostic = [row["code"] for row in sorted(results, key=lambda item: (
        item.get("intermediate_12_to_6m_return_pct") is None,
        -(item.get("intermediate_12_to_6m_return_pct") or 0), item["code"]
    )) if (row.get("intermediate_12_to_6m_return_pct") or 0) > 0
                 and row.get("close_above_sma20") and row.get("sma20_above_sma60")
                 and not row["recent_negative_lead"]][:3]
    return {"schema_version": 1, "as_of": as_of, "source": source, "captured_at": captured,
            "price_basis": adjustment, "instruments": results,
            "decision_at": decision_at.isoformat(),
            "available_by_decision_at": available_by_decision,
            "post_move_diagnostic": diagnostic,
            "pre_move_candidates": [],
            "candidate_status": "상승 전 근거·미래 성과 검증 전",
            "new_listing_observation": listings,
            "market_evidence": snapshot.get("market_evidence"),
            "calendar": snapshot.get("calendar"), "ranking_at": snapshot.get("ranking_at"),
            "ranking_at_by_type": snapshot.get("ranking_at_by_type"),
            "overall_status": "평가 보류", "missing_checks": ["상승 전 시점의 후보 근거", "기업 재무", "공시·뉴스 원문", "유동성·비용", "미래 성과 검증"],
            "message_preview": "국내 주식 사전 후보 검증 중: 상승 뒤 순위는 추천 근거가 아닙니다. 추천 별점은 보류합니다. 주문·전송 없음."}


def evaluate_file(path: Path, *, as_of):
    raw = path.read_bytes()
    if len(raw) > 2_000_000:
        raise ValueError("SNAPSHOT_TOO_LARGE")
    result = assess_snapshot(json.loads(raw), as_of=as_of)
    result["input_sha256"] = hashlib.sha256(raw).hexdigest()
    return result


def prepare_channel_draft(report, channel):
    """Render a reviewable message; this function cannot send it.

    Both channels retain the on-hold conclusion. A larger Discord limit is not
    permission to turn an unverified technical screen into a recommendation.
    """
    if channel not in ("kakao", "discord"):
        raise ValueError("UNSUPPORTED_CHANNEL")
    if report.get("overall_status") != "평가 보류" or report.get("pre_move_candidates") or any(
        row.get("rating") is not None for row in report.get("instruments", [])
    ):
        raise ValueError("RATING_REQUIRES_REVIEW")
    day = _day(report.get("as_of")).isoformat()
    count = len(report.get("instruments", []))
    ready = sum(row.get("technical_status") == "계산 완료" for row in report["instruments"])
    if channel == "kakao":
        content = (f"{day} 국내 주식 시험 평가: {count}종목 중 {ready}종목 일봉 계산 완료. "
                   "상승 전 후보의 근거와 미래 성과 검증 전이므로 추천은 보류합니다. 주문 없음.")
        limit = 200
    else:
        timing = ("08:30 이후 수집된 자료는 아침 판단에 사용할 수 없습니다.\n"
                  if not report.get("available_by_decision_at") else "")
        content = (f"**{day} 국내 주식 브리핑 · 시험 평가**\n"
                   f"일봉 계산: {ready}/{count}종목. {timing}"
                   "상승 전 후보의 공시·기업 근거와 미래 성과는 아직 검증 전입니다.\n"
                   "**사전 매수 후보·별점: 평가 보류**\n주문 없음.")
        limit = 2000
    if len(content) > limit:
        raise ValueError("MESSAGE_TOO_LONG")
    return {"channel": channel, "status": "DRAFT_ONLY", "content": content,
            "character_count": len(content), "limit": limit}
