import asyncio
import hashlib
import io
import json
import zipfile
from datetime import datetime

import httpx
import pytest

from backend.app import korean_news as news
from backend.app.discord_commands import write_private_json
from backend.app.korean_research import KST, render_research_report
from backend.app.morning_briefing import analysis_prompt, compile_analysis, selected_codes

NOW = datetime(2026, 9, 28, 8, 30, tzinfo=KST)
WINDOW = {"start_date": "2026-09-25", "information_cutoff": NOW.isoformat()}


def article(identifier="one", published="2026-09-27T12:00:00+09:00", source="et"):
    text = "테스트전자 공급 계약에 대한 실제 원문 내용입니다. " * 15
    return {"id": identifier, "title": "테스트전자 신규 계약", "text": text,
            "url": "https://www.etnews.com/20260927000001", "source_id": source,
            "publisher": "테스트 매체", "kind": "news", "status": "ORIGINAL_FETCHED",
            "published_at": published, "captured_at": "2026-09-28T08:00:00+09:00",
            "content_sha256": hashlib.sha256((text + identifier).encode()).hexdigest()}


def test_weekend_archive_and_cutoff_exclude_late_updates_and_deduplicate():
    weekend = article()
    late = {**article("two"), "modified_at": "2026-09-28T08:31:00+09:00"}
    after = article("three", "2026-09-28T08:31:00+09:00")
    copy = {**weekend, "id": "copy", "source_id": "fn"}
    before = article("old", "2026-09-24T22:00:00+09:00")
    assert len(news.choose_versions([weekend, late, after, copy, before], WINDOW)) == 1


def test_date_only_policy_never_assumed_available_before_first_observation():
    value, precision = news.publication_time("2026.09.28", NOW)
    assert value == NOW and "UPPER_BOUND" in precision
    prior, _ = news.publication_time("2026.09.27", NOW)
    assert prior.hour == 23 and prior.day == 27
    assert news.choose_versions([article(published=value.isoformat())],
                                {**WINDOW, "information_cutoff": "2026-09-28T08:10:00+09:00"}) == []


def test_balancing_preserves_old_weekend_and_policy_when_new_feed_is_busy():
    articles = [article(str(i), "2026-09-28T07:00:00+09:00") for i in range(100)]
    articles += [article("weekend", source="msit"), article("friday", "2026-09-25T16:00:00+09:00")]
    assert {a["id"] for a in news.balanced_articles(articles, 3)} == {"0", "weekend", "friday"}


@pytest.mark.asyncio
async def test_external_redirect_and_paywall_or_missing_original_are_rejected():
    async def redirect(request):
        return httpx.Response(302, headers={"location": "https://untrusted.invalid/article"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as http:
        with pytest.raises(ValueError, match="URL_NOT_ALLOWED"):
            await news.fetch(http, article()["url"])
    for markup in ('<h1>제목만 있음</h1>', '<script>{"isAccessibleForFree":false}</script>'):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=markup))) as http:
            with pytest.raises(ValueError):
                await news.read_original(http, article())


def test_hwpx_extraction_and_unsafe_xml_rejection():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Contents/section0.xml", '<p xmlns:h="urn:test"><h:t>확정된 바 없습니다</h:t></p>')
    assert news.hwpx_text(buffer.getvalue()) == "확정된 바 없습니다"
    for raw in (b'<!DOCTYPE a [<!ENTITY x "x">]><a>&x;</a>', '<!DOCTYPE a><a/>'.encode("utf-16")):
        with pytest.raises(ValueError, match="UNSAFE"):
            news.xml_root(raw)


def test_policy_embargo_is_later_than_distribution_date():
    content = "보도 시점 2026. 9. 29.(화) 10:30 (석간) 배포 2026. 9. 28.(월) 14:00 발표 본문"
    assert news.policy_release_time(content) == datetime(2026, 9, 29, 10, 30, tzinfo=KST)
    assert news.policy_release_time("본문 중 행사 일정 2026. 9. 29. 10:30") is None
    old_archive = {**article(published="2026-09-27T23:59:59+09:00"), "kind": "policy", "text": content}
    assert news.choose_versions([old_archive], WINDOW) == []


@pytest.mark.asyncio
async def test_feed_failure_does_not_erase_weekend_archive(tmp_path, monkeypatch):
    saved = article()
    write_private_json(tmp_path / "data/briefings/news/2026-09-27/one.json", saved)
    async def unavailable(*args, **kwargs):
        raise httpx.ConnectError("test")
    monkeypatch.setattr(news, "fetch", unavailable)
    result = await news.collect_news(tmp_path, WINDOW, sources=news.SOURCES[:1])
    assert result["articles"] == [saved]
    assert result["sources"][0]["status"] == "FAILED"


@pytest.mark.asyncio
async def test_timeout_preserves_archive_and_records_source_failure(tmp_path, monkeypatch):
    async def slow(*args, **kwargs):
        await asyncio.sleep(10)
    monkeypatch.setattr(news, "fetch", slow)
    result = await news.collect_news(tmp_path, WINDOW, sources=news.SOURCES[:1], timeout=0.01)
    assert result["sources"][0]["status"] == "TIMED_OUT"


def test_news_only_company_and_global_prompt_originals(monkeypatch):
    monkeypatch.setattr("backend.app.morning_briefing.now_kst", lambda: NOW)
    a = article()
    assert news.company_mentions(a, {"stocks": [{"code": "123456", "name": "테스트전자"}]}) == ["123456"]
    assert selected_codes({"codes": ["123456"]}, {"all_filings": [], "news_codes": ["123456"]}) == ["123456"]
    packet = {"code": "123456", "originals": [], "financials": [], "news_originals": [a]}
    prompt = analysis_prompt([packet, {**packet, "code": "222222"}], NOW.isoformat())
    body = json.loads(prompt.split("\n", 1)[1])
    assert len(body["news_originals"]) == 1
    assert body["companies"][0]["news_originals"] == ["one"]
    note = {"code": "123456", "receipts": [], "news_ids": ["one"], "action": "관찰",
            "conclusion": "보도 근거 관찰", "facts": ["계약 보도 확인"], "impact": "영향 미확정",
            "priced_in": "가격 잠정", "risk": "공시 확인 필요", "next_check": "계약 공시 확인",
            "invalidation": "계약 부인", "financial_read": "재무 미완료"}
    prices = {"universe_size": 2600, "research_input": {"stocks": [{"code": "123456", "name": "테스트전자",
              "market": "KOSPI", "bars": [], "price_verified": False}]}}
    response = {"stocks": [note], "market_news_ids": ["one"], "market_summary": "정책 확정 여부를 확인해야 합니다."}
    report = compile_analysis(response, [packet], prices, cutoff=NOW.isoformat(), summary="주말 포함")
    assert report["all_rows"][0]["analysis"] and report["all_rows"][0]["rating"] is None
    assert "시장·정책에서 확인한 점" in render_research_report(report, today="2026-09-28")
    with pytest.raises(ValueError, match="REFERENCE"):
        compile_analysis({**response, "stocks": [{**note, "news_ids": ["invented"]}]}, [packet], prices,
                         cutoff=NOW.isoformat(), summary="범위")
    with pytest.raises(ValueError, match="MARKET_NEWS_REFERENCE"):
        compile_analysis({**response, "market_news_ids": ["invented"]}, [packet], prices,
                         cutoff=NOW.isoformat(), summary="범위")
    with pytest.raises(ValueError, match="NEWS_ORIGINAL_AFTER_CUTOFF"):
        compile_analysis(response, [{**packet, "news_originals": [{**a, "modified_at": "2026-09-28T08:31:00+09:00"}]}],
                         prices, cutoff=NOW.isoformat(), summary="범위")
