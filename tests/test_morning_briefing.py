import json
from copy import deepcopy
from datetime import date, datetime, timedelta

import httpx
import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import KST
from backend.app.morning_briefing import analysis_packets, compile_analysis, ready_artifact, selected_codes
from backend.app.morning_delivery import post_pages, validate_artifact
from backend.app.morning_sources import DailyTimes, analysis_window, collect_discovery, filings_in_window

NOW = datetime(2026, 9, 29, 8, 30, tzinfo=KST)


@pytest.mark.parametrize("previous,current", [
    ("2026-09-18", "2026-09-21"),  # Friday through Monday, both weekend days included.
    ("2026-09-28", "2026-09-30"),  # Synthetic exchange calendar: intervening public holiday.
    ("2026-09-23", "2026-09-28"),  # Multi-day closure plus weekend.
    ("2026-09-25", "2026-10-20"),  # Synthetic closure longer than the former 14-day limit.
])
def test_previous_trading_day_window_includes_every_closed_day(previous, current):
    cutoff = datetime.fromisoformat(current + "T08:10:00+09:00")
    calendar = {"today": {"date": current}, "previousBusinessDay": {"date": previous}}
    window = analysis_window(calendar, cutoff)
    first = date.fromisoformat(previous)
    gap = (cutoff.date() - first).days
    assert window["lookback_days"] >= gap
    assert window["intervening_closed_days"] == gap - 1
    rows = [{"published_at": (first + timedelta(days=i)).isoformat() + "T07:00:00+09:00",
             "title": "공급계약" if i % 2 else "계약 해지"} for i in range(-1, gap + 1)]
    rows.append({"published_at": current + "T08:11:00+09:00", "title": "마감 이후"})
    actual = filings_in_window({"all_filings": rows}, window)
    assert [r["published_at"][:10] for r in actual] == [
        (first + timedelta(days=i)).isoformat() for i in range(gap + 1)]


def test_bad_exchange_dates_fail_instead_of_assuming_yesterday():
    with pytest.raises(ValueError, match="PREVIOUS_TRADING_DAY_REQUIRED"):
        analysis_window({"today": {"date": "2026-09-29"}}, NOW)
    with pytest.raises(ValueError, match="INVALID_TRADING_DAY_WINDOW"):
        analysis_window({"today": {"date": "2026-09-29"}, "previousBusinessDay": {"date": "2026-09-29"}}, NOW)


@pytest.mark.asyncio
async def test_extended_holiday_window_reaches_dart_request(tmp_path, monkeypatch):
    calls = []
    class FakeDart:
        def __init__(self, key):
            pass

        async def disclosures(self, *, decision_at, days):
            calls.append(days)
            return {"disclosures": []}

        async def close(self):
            pass

    async def no_today(*args):
        return []

    monkeypatch.setattr("backend.app.morning_sources.DartClient", FakeDart)
    monkeypatch.setattr("backend.app.morning_sources.morning_filings", no_today)
    write_private_json(tmp_path / "data/opendart/credentials.json", {"api_key": "test-only"})
    window = analysis_window({"today": {"date": "2026-09-29"},
                              "previousBusinessDay": {"date": "2026-09-01"}}, NOW)
    scan = await collect_discovery(tmp_path, {"stocks": []}, NOW, tmp_path, window=window)
    assert calls == [28]
    assert scan["analysis_window"]["start_date"] == "2026-09-01"


def artifact(monkeypatch):
    monkeypatch.setattr("backend.app.morning_briefing.now_kst", lambda: NOW)
    return ready_artifact("2026-09-29", "2026-09-29T08:10:00+09:00", "오늘 자료")


def test_delivery_refuses_stale_future_or_modified_report(monkeypatch):
    data = artifact(monkeypatch)
    assert validate_artifact(data, NOW) == ["오늘 자료"]
    for change in ({"date": "2026-09-28"}, {"generated_at": "2026-09-29T08:31:00+09:00"},
                   {"information_cutoff": "2026-09-29T04:59:59+09:00"}, {"pages": ["변조"]}):
        with pytest.raises(ValueError):
            validate_artifact({**data, **change}, NOW)
    assert validate_artifact({**data, 'information_cutoff': '2026-09-29T05:00:00+09:00'}, NOW)


@pytest.mark.asyncio
async def test_post_reserves_before_request_and_restart_does_not_duplicate(tmp_path):
    ledger = tmp_path / "ledger.json"
    calls = []
    async def handle(request):
        assert read_json(ledger)["pages"][-1]["status"] == "RESERVED"
        body = json.loads(request.content)
        assert body["allowed_mentions"] == {"parse": []} and body["enforce_nonce"] is True
        calls.append(body)
        return httpx.Response(200, json={"id": str(len(calls)), "channel_id": "123"})
    config = {"send_enabled": True, "live_trading_enabled": False, "channel_id": "123"}
    async with httpx.AsyncClient(base_url="https://discord.com/api/v10/", transport=httpx.MockTransport(handle)) as http:
        assert await post_pages(http, config, ["one", "two"], ledger, key="today") == "SENT"
        assert await post_pages(http, config, ["one", "two"], ledger, key="today") == "SENT"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_uncertain_delivery_is_never_automatically_retried(tmp_path):
    calls = []
    async def handle(request):
        calls.append(request)
        raise httpx.ReadTimeout("test")
    config = {"send_enabled": True, "live_trading_enabled": False, "channel_id": "123"}
    ledger = tmp_path / "ledger.json"
    async with httpx.AsyncClient(base_url="https://discord.com/api/v10/", transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(ValueError, match="UNCERTAIN"):
            await post_pages(http, config, ["one"], ledger, key="today")
        assert await post_pages(http, config, ["one"], ledger, key="today") == "UNCERTAIN"
        config["live_trading_enabled"] = True
        with pytest.raises(ValueError, match="NOT_AUTHORIZED"):
            await post_pages(http, config, ["one"], ledger, key="today")
    assert len(calls) == 1


def test_public_time_parser_uses_actual_table_time():
    parser = DailyTimes()
    parser.feed('<input name="totalCnt" value="1"><tr><td>07:38</td><td>'
                '<a href="/dsaf001/main.do?rcpNo=20260928000001">임상</a></td></tr>')
    assert parser.total == 1 and parser.rows == {"20260928000001": "07:38"}


@pytest.mark.asyncio
async def test_first_page_permission_rejection_can_retry_after_fix(tmp_path):
    calls = []
    async def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(403, json={"code": 50013})
        return httpx.Response(200, json={"id": "1", "channel_id": "123"})
    config = {"send_enabled": True, "live_trading_enabled": False, "channel_id": "123"}
    ledger = tmp_path / "ledger.json"
    async with httpx.AsyncClient(base_url="https://discord.com/api/v10/", transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(ValueError, match="REJECTED"):
            await post_pages(http, config, ["one"], ledger, key="today")
        assert read_json(ledger)["status"] == "REJECTED"
        assert await post_pages(http, config, ["one"], ledger, key="today") == "SENT"


def test_ai_cannot_invent_selection_codes_or_hide_duplicates():
    scan = {"all_filings": [{"code": "123456"}]}
    assert selected_codes({"codes": ["123456"]}, scan) == ["123456"]
    for codes in (["999999"], ["123456", "123456"]):
        with pytest.raises(ValueError):
            selected_codes({"codes": codes}, scan)


@pytest.mark.parametrize("cached_date_only", [False, True])
def test_ai_analysis_requires_original_references_and_never_awards_unverified_stars(monkeypatch, cached_date_only):
    monkeypatch.setattr("backend.app.morning_briefing.now_kst", lambda: NOW)
    note = {"code": "123456", "receipts": ["20260928000001"], "action": "관찰",
            "conclusion": "테스트 판단", "facts": ["테스트 사실"], "impact": "영향 미확정",
            "priced_in": "가격 잠정", "risk": "위험 검토 필요", "next_check": "계약 이행 확인",
            "invalidation": "계약 취소", "financial_read": "재무 미완료"}
    packet = {"code": "123456", "originals": [{"rcept_no": "20260928000001", "title": "테스트 계약",
        "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260928000001",
        "published_at": "2026-09-28T16:00:00+09:00", "captured_at": "2026-09-29T08:11:00+09:00",
        "archive_sha256": "test"}]}
    if cached_date_only:
        packet["originals"][0].update(published_at="2026-09-28T23:59:59.999999+09:00",
                                      captured_at="2026-09-28T13:00:00+09:00",
                                      timestamp_precision="DATE_ONLY_UPPER_BOUND")
    price = {"universe_size": 2603, "research_input": {"stocks": [{"code": "123456", "name": "테스트",
             "market": "KOSDAQ", "bars": [], "price_verified": False}]}}
    report = compile_analysis({"stocks": [note]}, [packet], price, cutoff="2026-09-29T08:10:00+09:00", summary="범위")
    assert report["all_rows"][0]["analysis"] and not report["recommended"]
    assert report["all_rows"][0]["rating"] is None
    bad = deepcopy(note)
    bad["receipts"] = ["20260928009999"]
    with pytest.raises(ValueError, match="REFERENCE"):
        compile_analysis({"stocks": [bad]}, [packet], price, cutoff="2026-09-29T08:10:00+09:00", summary="범위")


def test_financial_prompt_keeps_cashflow_and_original_but_declares_limited_scope():
    packet = {"originals": [{"text": "모든 원문"}], "financials": [
        {"account_id": "ifrs-full_CashFlowsFromUsedInOperatingActivities", "thstrm_amount": "-100"},
        {"account_id": "non_core", "thstrm_amount": "999"}]}
    out = analysis_packets([packet])[0]
    assert out["originals"] == packet["originals"]
    assert len(out["financials"]) == 1 and out["financials"][0]["thstrm_amount"] == "-100"
    assert "전체 주석 감사 아님" in out["financial_scope"]
