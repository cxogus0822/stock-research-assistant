import hashlib
import json
from copy import deepcopy
from datetime import datetime

import pytest

from backend.app.korean_research import KST, build_research_report, render_research_report
from backend.app.morning_delivery import validate_artifact
from backend.app.us_briefing import render_report, session_schedule
from backend.app.us_delivery import validate_us_artifact
from tests.test_korean_research import attach_analysis, bundle


def korean_data():
    data = bundle()
    template = data["stocks"][0]
    stocks = []
    for code, target in [("333333", 3), ("555555", 5), ("222222", 2), ("999999", None)]:
        stock = {**deepcopy(template), "code": code, "name": "종목" + code}
        if target == 3:
            stock["bars"][0]["close"] = 130
        elif target == 2:
            stock["events"].append({**stock["events"][0], "tone": "negative"})
        elif target is None:
            stock["financials"] = None
        attach_analysis(stock)
        stocks.append(stock)
    data["stocks"] = stocks
    return data


def us_report(stars):
    now = datetime(2026, 9, 29, 22, tzinfo=KST)
    return {"report_type": "US_RESEARCH_V1", "date": "2026-09-29", "schedule": session_schedule(now),
            "information_cutoff": now.isoformat(), "generated_at": now.isoformat(), "market_summary": "시장 요약",
            "stocks": [{"symbol": "CASE", "name": "검증종목", "action": "관찰", "conclusion": "사실",
                        "impact": "사업 영향", "risk": "위험", "invalidation": "철회", "next_check": "확인",
                        "grade": {"stars": stars, "score": 60}, "plan": {"reason": "가격 확인"}}],
            "coverage": {"universe_count": 5000, "original_count": 10, "candidate_count": 3,
                         "reviewed_count": 1, "start_date": "2026-09-28", "pending_candidates": 2}}, now


def old_artifact(report, day, now):
    pages = ["LEGACY_LOW_RATING_CARD"]
    return {"date": day, "status": "READY", "report": report,
            "information_cutoff": now.isoformat(), "generated_at": now.isoformat(), "pages": pages,
            "content_sha256": hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode()).hexdigest()}


def test_korean_three_star_boundary_keeps_full_research_and_filters_every_summary():
    report = build_research_report(korean_data())
    assert {r["code"]: r["rating"] for r in report["all_rows"]} == {
        "333333": 3, "555555": 5, "222222": 2, "999999": None,
    }
    assert {r["code"] for r in report["recommended"] + report["observations"]} == {"333333", "555555"}
    text = render_research_report(report, today="2026-09-29")
    assert "333333" in text and "555555" in text
    assert "222222" not in text and "999999" not in text
    assert "추천 목록 제외" in render_research_report(report, today="2026-09-29", code="222222")
    now = datetime(2026, 9, 29, 8, 30, tzinfo=KST)
    artifact = old_artifact(report, "2026-09-29", now)
    pages = "\n".join(validate_artifact(artifact, now))
    assert "333333" in pages and "555555" in pages
    assert "222222" not in pages and "999999" not in pages and "LEGACY" not in pages


def test_korean_no_qualifying_stock_does_not_fill_slots_or_suggest_a_code():
    data = korean_data()
    data["stocks"] = data["stocks"][2:]
    report = build_research_report(data)
    assert len(report["all_rows"]) == 2 and not report["recommended"] and not report["observations"]
    text = render_research_report(report, today="2026-09-29")
    assert "별 3개 이상 조건을 충족한 종목이 없습니다" in text
    assert "222222" not in text and "999999" not in text and "/브리핑 종목코드:" not in text


@pytest.mark.parametrize("stars", [None, 0, 1, 2, 3, 4, 5])
def test_us_summary_and_prepared_delivery_enforce_three_stars(stars):
    report, now = us_report(stars)
    original = deepcopy(report)
    summary = render_report(report, now)
    artifact = old_artifact(report, report["date"], now)
    sent = "\n".join(validate_us_artifact(artifact, now, report["schedule"]))
    allowed = stars is not None and stars >= 3
    for text in (summary, sent):
        assert ("CASE" in text) == allowed
        if not allowed:
            assert "별 3개 이상 조건을 충족한 종목이 없습니다" in text
    assert "LEGACY" not in sent and report == original
    if not allowed:
        assert "추천 목록 제외" in render_report(report, now, "CASE")


def test_us_empty_recommendations_after_analysis_are_deliverable_with_pending_research():
    report, now = us_report(2)
    report["stocks"] = []
    artifact = old_artifact(report, report["date"], now)
    text = "\n".join(validate_us_artifact(artifact, now, report["schedule"]))
    assert "조건을 충족한 종목이 없습니다" in text and "나머지 종목은 조사 중" in text
