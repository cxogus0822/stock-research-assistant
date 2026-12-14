import asyncio
import hashlib
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.app.discord_commands import write_private_json
from backend.app.korean_research import KST
from backend.app.us_macro_analysis import checked_points, prepare_market_context, render_market_context
from backend.app.us_macro_sources import bea_release, collect_macro_sources, market_originals, official_items

NOW = datetime(2026, 10, 26, 15, tzinfo=KST)
FED = ("fed_monetary", "연준 통화정책", "https://www.federalreserve.gov/feed.xml")
BLS = ("bls_cpi", "BLS 소비자물가", "https://www.bls.gov/feed/cpi.rss")
BODY = "The official economic release describes the reporting period and the published change. " * 5


def rss(*, body=BODY, stamp="Fri, 23 Oct 2026 12:00:00 GMT", url="https://www.federalreserve.gov/release"):
    return f"<rss><channel><item><title>Official release</title><link>{url}</link><pubDate>{stamp}</pubDate><description>{body}</description></item></channel></rss>"


def original(**updates):
    return {"id": "macro-test", "kind": "policy", "source": "연준 통화정책", "topic": "fed_monetary",
            "text": BODY, "title": "Official release", "sha256": hashlib.sha256(BODY.encode()).hexdigest(),
            "published_at": (NOW - timedelta(days=4)).isoformat(), "modified_at": (NOW - timedelta(days=4)).isoformat(),
            "captured_at": (NOW - timedelta(days=3)).isoformat(), "url": "https://www.federalreserve.gov/release",
            "content_scope": "FULL_TEXT", "evidence_period": "BACKGROUND", **updates}


def response(ref="macro-test", quote=BODY[:70]):
    return {"points": [{"reference": ref, "excerpt": quote, "text": "해당 기간의 공식 발표를 시장 배경으로 확인했습니다."}]}


def test_atom_dates_summary_and_untrusted_links():
    raw = '''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <title>Consumer prices</title><link href="https://www.bls.gov/news.release/archives/cpi.htm"/>
    <published>2026-10-14T07:50:31.2-04:00</published><updated>2026-10-14T07:50:31.2-04:00</updated>
    <content>&lt;p&gt;Official summary&lt;/p&gt;&lt;script&gt;bad&lt;/script&gt;</content></entry></feed>'''
    items, invalid = official_items(raw.encode(), BLS, NOW)
    assert len(items) == 1 and invalid == 0
    assert items[0]["feed_summary"] == "Official summary"
    assert items[0]["kind"] == "policy"
    assert official_items(raw.replace("2026-10-14", "2026-10-27").encode(), BLS, NOW) == ([], 0)
    assert official_items(raw.replace("www.bls.gov", "www.nasdaq.com").encode(), BLS, NOW) == ([], 1)


@pytest.mark.parametrize("raw", [b"<html>blocked</html>", b"<rss><channel/></rss>", b"not xml"])
def test_invalid_or_empty_feed_is_not_a_success(raw):
    with pytest.raises(ValueError, match="US_MACRO_FEED"):
        official_items(raw, FED, NOW)


async def test_retry_then_full_text_and_cache_reuse(tmp_path, monkeypatch):
    import backend.app.us_macro_sources as sources
    monkeypatch.setattr(sources, "SOURCES", (FED,))
    monkeypatch.setattr(sources.asyncio, "sleep", AsyncMock())
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, text=rss() if request.url.path == "/feed.xml" else f'<div id="article">{BODY}<script>bad</script></div>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await collect_macro_sources(tmp_path, now=NOW, http=http)
        assert result["original_count"] == 1 and not result["incomplete"]
        await collect_macro_sources(tmp_path, now=NOW + timedelta(minutes=15), http=http)
    assert calls.count("/release") == 1
    rows = market_originals(tmp_path, NOW - timedelta(days=1), NOW)
    assert len(rows) == 1 and "bad" not in rows[0]["text"] and rows[0]["evidence_period"] == "BACKGROUND"


async def test_blocked_body_uses_labeled_official_summary_and_retries_next_run(tmp_path, monkeypatch):
    import backend.app.us_macro_sources as sources
    monkeypatch.setattr(sources, "SOURCES", (FED,))
    blocked = [True]

    def handler(request):
        if request.url.path == "/feed.xml":
            return httpx.Response(200, text=rss())
        return httpx.Response(403) if blocked[0] else httpx.Response(200, text=f'<div id="article">Full document {BODY}</div>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await collect_macro_sources(tmp_path, now=NOW, http=http)
        assert result["summary_count"] == 1 and result["incomplete"]
        assert result["sources"]["fed_monetary"]["failures"][0]["reason"] == "HTTP_403"
        rows = market_originals(tmp_path, NOW - timedelta(days=4), NOW)
        assert rows[0]["content_scope"] == "OFFICIAL_FEED_SUMMARY"
        blocked[0] = False
        later = NOW + timedelta(minutes=15)
        result = await collect_macro_sources(tmp_path, now=later, http=http)
    assert result["original_count"] == 1 and not result["incomplete"]
    assert market_originals(tmp_path, NOW - timedelta(days=4), later)[0]["content_scope"] == "FULL_TEXT"
    # A historical cutoff must still see the earlier official summary, never the later full text.
    assert market_originals(tmp_path, NOW - timedelta(days=4), NOW)[0]["content_scope"] == "OFFICIAL_FEED_SUMMARY"


async def test_failed_refresh_keeps_verified_full_text_and_survives_feed_rollover(tmp_path, monkeypatch):
    import backend.app.us_macro_sources as sources
    monkeypatch.setattr(sources, "SOURCES", (FED,))

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(
        200, text=rss() if r.url.path == "/feed.xml" else f'<div id="article">Full document {BODY}</div>'
    ))) as http:
        await collect_macro_sources(tmp_path, now=NOW, http=http)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))) as http:
        result = await collect_macro_sources(tmp_path, now=NOW + timedelta(days=1), http=http)
    assert result["incomplete"] and result["original_count"] == 1
    assert market_originals(tmp_path, NOW - timedelta(days=4), NOW + timedelta(days=1))[0]["content_scope"] == "FULL_TEXT"


async def test_one_slow_feed_does_not_block_other_sources(tmp_path, monkeypatch):
    import backend.app.us_macro_sources as sources
    monkeypatch.setattr(sources, "SOURCES", (FED, BLS))
    monkeypatch.setattr(sources, "SOURCE_TIMEOUT", 0.03)

    async def handler(request):
        if request.url.host == "www.bls.gov":
            await asyncio.sleep(10)
        return httpx.Response(200, text=rss() if request.url.path == "/feed.xml" else f'<div id="article">{BODY}</div>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await collect_macro_sources(tmp_path, now=NOW, http=http)
    assert result["original_count"] == 1
    assert result["sources"]["bls_cpi"]["status"] == "PARTIAL"
    assert result["sources"]["fed_monetary"]["status"] == "READY"


def test_archive_rejects_future_stale_and_corrupt_data(tmp_path):
    archive = tmp_path / "data/briefings/us/macro/originals"
    rows = [original(), original(id="bad", text="tampered"),
            original(id="future", captured_at=(NOW + timedelta(minutes=1)).isoformat()),
            original(id="stale", published_at=(NOW - timedelta(days=61)).isoformat())]
    for row in rows:
        write_private_json(archive / (row["id"] + ".json"), row)
    result = market_originals(tmp_path, NOW - timedelta(days=1), NOW)
    assert [r["id"] for r in result] == ["macro-test"]


@pytest.mark.parametrize("result", [response("fake"), response(quote="This quote does not exist."), {"points": []}])
def test_market_summary_requires_original_reference_and_verbatim_evidence(result):
    with pytest.raises(ValueError, match="US_MACRO"):
        checked_points(result, [original()])


async def test_analysis_retries_invalid_response_reuses_cache_and_refreshes_on_content_change(tmp_path):
    analyze = AsyncMock(side_effect=[response("fake"), response(), response()])
    first = await prepare_market_context([original()], tmp_path, analyze, None)
    assert first["market_analysis_status"] == "READY" and analyze.await_count == 2
    cached = await prepare_market_context([original()], tmp_path, analyze, None)
    assert cached["market_points"] == first["market_points"] and analyze.await_count == 2
    changed = original(text=BODY + "revised", sha256=hashlib.sha256((BODY + "revised").encode()).hexdigest())
    await prepare_market_context([changed], tmp_path, analyze, None)
    assert analyze.await_count == 3


async def test_analysis_failure_is_not_mislabeled_missing_evidence(tmp_path):
    analyze = AsyncMock(side_effect=ValueError("AI_FAILED"))
    result = await prepare_market_context([original(content_scope="OFFICIAL_FEED_SUMMARY")], tmp_path, analyze, None)
    assert result["market_analysis_status"] == "ANALYSIS_PENDING"
    assert result["market_ids"] == ["macro-test"]
    text = render_market_context(result)
    assert "자료는 확보" in text and "배경 자료" in text and "공식 요약" in text
    assert "10/22" in text and "https://www.federalreserve.gov/release" in text
    assert not list(tmp_path.glob("market-*.json"))


async def test_no_evidence_does_not_call_model(tmp_path):
    analyze = AsyncMock()
    result = await prepare_market_context([], tmp_path, analyze, None)
    assert result["market_analysis_status"] == "SOURCE_PENDING"
    analyze.assert_not_awaited()


async def test_market_analysis_uses_longer_request_window_with_total_budget(tmp_path, monkeypatch):
    import backend.app.us_macro_analysis as module
    timeouts = []

    async def wait_for(operation, timeout):
        timeouts.append(timeout)
        return await operation

    monkeypatch.setattr(module.asyncio, 'wait_for', wait_for)
    result = await prepare_market_context([original()], tmp_path, AsyncMock(return_value=response()), None)
    assert result['market_analysis_status'] == 'READY'
    assert timeouts == [90]
    await prepare_market_context([original(id='short-budget')], tmp_path,
                                 AsyncMock(side_effect=ValueError('AI_FAILED')), None, budget=7)
    assert all(0 < limit <= 7 for limit in timeouts[1:])


async def test_bea_listing_recovers_pce_omitted_from_rss(tmp_path, monkeypatch):
    import backend.app.us_macro_sources as sources
    source = ("bea", "BEA 경제지표", "https://apps.bea.gov/rss/rss.xml")
    monkeypatch.setattr(sources, "SOURCES", (source,))
    paths = {
        "/news/2026/personal-income-and-outlays-august-2026": "Personal Income and Outlays, August 2026",
        "/news/2026/gdp-third-estimate": "GDP (Third Estimate), Second Quarter 2026",
        "/news/2026/us-international-trade-goods-and-services-august-2026": "U.S. International Trade in Goods and Services, August 2026",
    }

    def release(title):
        return f'<h1>News Release</h1><h1>{title}</h1><div>EMBARGOED UNTIL RELEASE AT 8:30 a.m. EDT, Wednesday, September 30, 2026</div><div class="release-body">{BODY}</div>'

    def handler(request):
        if request.url.path.endswith("rss.xml"):
            return httpx.Response(200, text=rss(url="https://www.bea.gov/news/2026/gdp-third-estimate").replace("Official release", "GDP (Third Estimate)"))
        if request.url.path == "/news/glance":
            return httpx.Response(200, text="".join(f'<a href="{p}">{t}</a>' for p, t in paths.items()))
        return httpx.Response(200, text=release(paths[request.url.path]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await collect_macro_sources(tmp_path, now=NOW, http=http)
    assert not result["incomplete"] and result["original_count"] == 3
    rows = market_originals(tmp_path, NOW - timedelta(days=1), NOW)
    assert {a["topic"] for a in rows} == {"bea_pce", "bea_gdp", "bea_trade"}
    assert all(a["title"] != "News Release" for a in rows)
    assert bea_release(release(paths[next(iter(paths))]).encode(), "https://www.bea.gov/pce", source,
                       datetime(2026, 9, 30, 21, 29, tzinfo=KST)) is None


async def test_large_bls_body_is_archived_in_full(tmp_path, monkeypatch):
    import backend.app.us_macro_sources as sources
    monkeypatch.setattr(sources, "SOURCES", (BLS,))
    body = BODY * 300

    def handler(request):
        return httpx.Response(200, text=rss(url="https://www.bls.gov/release") if request.url.path.endswith(".rss")
                              else f'<nav>skip</nav><div id="bodytext">{body}</div><footer>skip</footer>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await collect_macro_sources(tmp_path, now=NOW, http=http)
    assert result["original_count"] == 1 and not result["incomplete"]
    assert market_originals(tmp_path, NOW - timedelta(days=4), NOW)[0]["text"] == body.strip()


def test_market_analysis_pending_still_needs_recovery():
    from scripts.us_briefing import analysis_complete
    for status in ("SOURCE_PENDING", "ANALYSIS_PENDING"):
        assert not analysis_complete({"report": {"coverage": {}, "market_analysis_status": status}})
    assert analysis_complete({"report": {"coverage": {}, "market_analysis_status": "READY"}})
