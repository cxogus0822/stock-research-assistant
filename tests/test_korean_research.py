from copy import deepcopy
from datetime import date, timedelta

import pytest

from backend.app.korean_research import (
    analysis_input_hash,
    build_research_report,
    render_research_report,
    split_discord_markdown,
)


def attach_analysis(stock):
    stock["disclosure_analysis"] = {
        "reviewer": "TEST_FIXTURE_ONLY", "reviewed_at": "2026-09-29T08:10:00+09:00",
        "source_urls": [stock["events"][0]["url"]], "input_sha256": analysis_input_hash(stock),
        "action": "관찰", "conclusion": "확정 계약이나 이익률 검토는 별도 필요",
        "facts": ["가상 계약 100억원 확인"], "impact": "매출 기회이며 확정 이익은 아님",
        "priced_in": "가격 반영 정도는 확정할 수 없음", "risk": "납기 지연 가능성",
        "financial_read": "가상 재무 개선", "next_check": "검수·대금 회수 점검",
        "invalidation": "테스트용 계약 취소"}


def bundle():
    source = {"url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260928000001",
              "published_at": "2026-09-28T15:00:00+09:00", "captured_at": "2026-09-29T08:00:00+09:00",
              "reviewed": True, "reviewer": "TEST_FIXTURE_ONLY"}
    stock = {"code": "005930", "name": "검증용 가상 사례", "market": "KOSPI",
             "bars": [{"date": (date(2026, 9, 28) - timedelta(days=i)).isoformat(),
                       "close": 100, "volume": 10_000_000} for i in range(30)],
             "price_basis": "adjusted", "price_verified": True, "price_source": source,
             "events": [{**source, "title": "테스트용 수주", "tone": "positive", "source_type": "primary",
                         "material": True, "forward_event": True}],
             "financials": {**source, "revenue_yoy_pct": 20, "operating_profit_yoy_pct": 30,
                            "operating_profit": 10, "operating_cashflow": 20, "debt_to_equity_pct": 50},
             "valuation": {**source, "method": "forward_eps_times_pe", "forward_eps": 10,
                           "pe_low": 14, "pe_high": 18, "assumptions": "가상 EPS/PER; 실제 종목 자료 아님"},
             "risk_review": {**source, "blockers": [], "material_adverse": False},
             "invalidation": "테스트용 계약 취소", "risk_note": "테스트 전용"}
    attach_analysis(stock)
    return {"schema_version": 2, "decision_at": "2026-09-29T08:30:00+09:00",
            "universe_size": 2603, "stocks": [stock]}


def test_complete_fixture_scores_transparently_without_order_authorization():
    report = build_research_report(bundle())
    row = report["recommended"][0]
    assert row["rating"] == 5 and sum(row["score_breakdown"].values()) == 100
    assert row["entry_range"]["low"] == 98 and row["entry_range"]["high"] == 112
    assert report["shortfall"] == 4
    assert report["review_status"] != "VERIFIED"


def test_morning_reconstruction_preserves_actual_capture_and_blocks_later_information():
    data = bundle()
    data.update(decision_at="2026-09-29T13:00:00+09:00", information_cutoff="2026-09-29T08:30:00+09:00",
                mode="RETROSPECTIVE_PUBLICATION_CUTOFF_NOT_LIVE_MORNING_RUN")
    stock = data["stocks"][0]
    stock["events"][0].update(published_at="2026-09-29T07:38:00+09:00", captured_at="2026-09-29T12:00:00+09:00")
    attach_analysis(stock)
    stock["disclosure_analysis"]["reviewed_at"] = "2026-09-29T12:30:00+09:00"
    report = build_research_report(data)
    assert report["all_rows"][0]["analysis"]
    assert "사후 재구성" in render_research_report(report, today="2026-09-29")
    stock["events"][0]["published_at"] = "2026-09-29T08:31:00+09:00"
    with pytest.raises(ValueError, match="EVIDENCE_AFTER"):
        build_research_report(data)
    stock["events"][0]["published_at"] = "2026-09-29T07:38:00+09:00"
    stock["bars"].append({"date": "2026-09-29", "close": 999, "volume": 100})
    with pytest.raises(ValueError, match="PRICE_AFTER"):
        build_research_report(data)


def test_observation_limit_is_applied_after_analysis_priority_not_stock_code():
    data = bundle()
    original = data["stocks"][0]
    data["stocks"] = [{**deepcopy(original), "code": f"{i:06d}"} for i in range(11)]
    for stock in data["stocks"]:
        stock["bars"][0]["close"] = 130  # Recent rise caps these observation fixtures at three stars.
        attach_analysis(stock)
    data["stocks"][-1]["disclosure_analysis"]["action"] = "우선 관찰"
    report = build_research_report(data)
    assert report["observations"][0]["code"] == "000010"
    assert len(report["observations"]) == 10


@pytest.mark.parametrize("field", ["financials", "valuation", "risk_review", "invalidation"])
def test_missing_evidence_never_gets_stars(field):
    data = bundle()
    del data["stocks"][0][field]
    report = build_research_report(data)
    assert not report["recommended"]
    assert report["all_rows"][0]["rating"] is None
    assert not report["observations"]


def test_future_capture_and_secondary_headline_do_not_verify_catalyst():
    for update in [{"captured_at": "2026-09-29T08:31:00+09:00"}, {"source_type": "secondary"}]:
        data = bundle()
        data["stocks"][0]["events"][0].update(update)
        assert build_research_report(data)["all_rows"][0]["rating"] is None


def test_current_day_price_is_excluded_and_twenty_session_return_is_correct():
    data = bundle()
    stock = data["stocks"][0]
    stock["bars"][0]["close"] = 110
    stock["bars"].append({"date": "2026-09-29", "close": 900, "volume": 1000})
    metric = build_research_report(data)["all_rows"][0]["metrics"]
    assert metric["close"] == 110
    assert metric["return_20d_pct"] == pytest.approx(10)


def test_recent_jump_and_negative_event_limit_stars():
    data = bundle()
    data["stocks"][0]["bars"][0]["close"] = 130
    attach_analysis(data["stocks"][0])
    assert build_research_report(data)["all_rows"][0]["rating"] <= 3
    data = bundle()
    negative = {**data["stocks"][0]["events"][0], "tone": "negative"}
    data["stocks"][0]["events"].append(negative)
    attach_analysis(data["stocks"][0])
    assert build_research_report(data)["all_rows"][0]["rating"] <= 2


def test_max_ten_across_both_markets_and_no_forced_five_recommendations():
    data = bundle()
    stock = data["stocks"][0]
    data["stocks"] = [{**deepcopy(stock), "code": f"{index:06d}",
                       "market": "KOSDAQ" if index % 2 else "KOSPI"} for index in range(12)]
    for stock in data["stocks"]:
        attach_analysis(stock)
    report = build_research_report(data)
    assert len(report["recommended"]) == 10
    assert {r["market"] for r in report["recommended"]} == {"KOSPI", "KOSDAQ"}
    for stock in data["stocks"]:
        stock["price_verified"] = False
    report = build_research_report(data)
    assert not report["observations"] and not report["recommended"]
    assert len(report["all_rows"]) == 12
    assert report["shortfall"] == 5


def test_renderer_recomputes_modified_stars_and_keeps_source_and_limits():
    data = bundle()
    data["stocks"][0]["financials"] = None
    stored = build_research_report(data)
    stored["all_rows"][0]["rating"] = 5
    detail = render_research_report(stored, today="2026-09-29", code="005930")
    assert "별점 미정" in detail and "★★★★★" not in detail
    assert "https://" not in detail and len(detail) < 2000
    assert stored["research_input"]["stocks"][0]["events"][0]["url"].startswith("https://dart.fss.or.kr")
    assert "매수 검토 범위: 미산정" in detail
    assert "최신 매도호가" in detail and "전일 종가를 매수 가격" in detail
    summary = render_research_report(stored, today="2026-09-29")
    assert "2,603개 중 1개" in summary and "추천 조건 충족 0개" in summary
    assert "별 3개 이상 조건을 충족한 종목이 없습니다" in summary
    assert "005930" not in summary
    # Changed evidence invalidates the old analysis; do not reuse its entry conditions.
    assert "매수 전 확인:" not in summary
    valid_summary = render_research_report(build_research_report(bundle()), today="2026-09-29")
    assert "매수 전 확인:" in valid_summary


def test_unpriced_or_nonfinite_valuation_is_not_rated():
    data = bundle()
    data["stocks"][0]["valuation"]["forward_eps"] = "NaN"
    assert build_research_report(data)["all_rows"][0]["rating"] is None


def test_ten_long_cards_keep_every_stock_and_risk_within_discord_limits():
    data = bundle()
    stock = data["stocks"][0]
    data["stocks"] = [{**deepcopy(stock), "code": f"{i:06d}", "name": "긴 종목명" * 8,
                       "risk_note": f"위험 {i}: " + "중요 위험 내용 " * 20} for i in range(10)]
    for stock in data["stocks"]:
        attach_analysis(stock)
        stock["disclosure_analysis"]["risk"] = stock["risk_note"]
    content = render_research_report(build_research_report(data), today="2026-09-29")
    pages = split_discord_markdown(content)
    assert len(pages) > 1 and all(len(page) <= 1900 for page in pages)
    assert "\n\n".join(pages) == content
    for i in range(10):
        assert content.count(f"· `{i:06d}`") == 1
        assert f"위험 {i}:" in content


def test_unanalyzed_headlines_and_links_do_not_become_user_facing_analysis():
    data = bundle()
    stock = data["stocks"][0]
    stock["events"] += [{**stock["events"][0], "tone": "negative", "title": "계약 취소 단서",
                         "reviewed": False, "url": "https://example.org/a)@everyone<test>"}]
    content = render_research_report(build_research_report(data), today="2026-09-29", code="005930")
    assert "계약 취소 단서" not in content and "테스트용 수주" not in content
    assert "@everyone" not in content and "https://" not in content
    assert "분석을 완료하지 못해 판단을 보류" in content


def test_long_analysis_pages_preserve_results_and_invalidation_but_hide_links():
    data = bundle()
    stock = data["stocks"][0]
    stock["events"] = [{**stock["events"][0], "url": "https://example.org/" + str(i) + "x" * 800,
                        "title": "상세 근거 " * 30} for i in range(3)]
    attach_analysis(stock)
    analysis = stock["disclosure_analysis"]
    analysis["facts"] = [f"확인 사실 {i}: " + "가상 계약 내용을 확인함. " * 20 for i in range(4)]
    for field in ("impact", "priced_in", "risk", "next_check", "financial_read"):
        analysis[field] = "가상 분석 내용: " * 25
    content = render_research_report(build_research_report(data), today="2026-09-29", code="005930")
    pages = split_discord_markdown(content)
    assert len(pages) > 1 and all(len(page) <= 1900 for page in pages)
    assert "https://" not in content
    assert all(fact in content for fact in analysis["facts"])
    assert "테스트용 계약 취소" in content and "예상 EPS" in content


@pytest.mark.parametrize("change", ["evidence", "future_review", "unknown_source", "missing_review"])
def test_analysis_requires_matching_evidence_known_sources_and_past_review(change):
    data = bundle()
    stock = data["stocks"][0]
    if change == "evidence":
        stock["events"][0]["title"] = "계약 취소로 정정됨"
    elif change == "future_review":
        stock["disclosure_analysis"]["reviewed_at"] = "2026-09-29T09:00:00+09:00"
    elif change == "unknown_source":
        stock["disclosure_analysis"]["source_urls"] = ["https://example.org/unknown"]
    else:
        del stock["disclosure_analysis"]
    report = build_research_report(data)
    assert report["all_rows"][0]["analysis"] is None
    assert not report["recommended"]
    content = render_research_report(report, today="2026-09-29", code="005930")
    assert "가상 계약 100억원 확인" not in content and "별점 미정" in content


def test_reviewed_exclusion_cannot_become_a_high_star_recommendation():
    data = bundle()
    data["stocks"][0]["disclosure_analysis"]["action"] = "추천 제외"
    report = build_research_report(data)
    assert report["all_rows"][0]["rating"] <= 2 and not report["recommended"]
    content = render_research_report(report, today="2026-09-29", code="005930")
    assert "추천 제외" in content and "가상 계약 100억원 확인" in content
