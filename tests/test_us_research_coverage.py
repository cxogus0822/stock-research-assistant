import hashlib
import json
import time
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.app.discord_commands import read_json
from backend.app.korean_research import KST
from backend.app.us_research_coverage import canonical_symbol, link_articles, screen_all
from backend.app.us_sec import collect_sec
from backend.app.us_sources import collect_us_news

NOW = datetime(2026, 9, 30, 21, 10, tzinfo=KST)


def article(symbol, index=0):
    text = "Actual company disclosure about operations and business risks. " * 5
    return dict(
        id=f"doc-{symbol}-{index}",
        symbols=[symbol],
        title=symbol,
        kind="sec_filing",
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        published_at=NOW.isoformat(),
        captured_at=NOW.isoformat(),
        modified_at=None,
        url="https://www.sec.gov/a",
    )


def test_symbol_and_full_company_name_linking_preserve_share_classes_without_guessing():
    universe = {"BRK-B": {}, "GOOG": {}, "GOOGL": {}, "ABC": {}, "XYZ": {}}
    assert canonical_symbol("brk.b", universe) == "BRK-B"
    assert canonical_symbol("MISSING", universe) is None
    a = article("BRK.B")
    b = {**article(""), "title": "ALPHABET INC. announces results", "symbols": []}
    c = {**article(""), "title": "Shared Company announces results", "symbols": []}
    rows, unmatched = link_articles(
        [a, b, c],
        universe,
        {"1": ["BRK-B"], "2": ["GOOG", "GOOGL"], "3": ["ABC"], "4": ["XYZ"]},
        {"1": "Berkshire Hathaway Inc", "2": "ALPHABET INC", "3": "Shared Company", "4": "Shared Company"},
    )
    assert rows[0]["symbols"] == ["BRK-B"]
    assert rows[1]["symbols"] == ["GOOG", "GOOGL"]
    assert rows[2]["symbols"] == [] and len(unmatched) == 1


async def test_all_screen_units_receive_decisions_and_restart_reuses_completed_units(tmp_path, monkeypatch):
    leads = [{"symbol": f"S{i}", "originals": [article(f"S{i}", j) for j in range(7)]} for i in range(35)]
    seen = []

    async def analyze(prompt, schema, **kwargs):
        batch = json.loads(prompt.split("\n", 1)[1])
        seen.extend(batch)
        return {
            "decisions": [
                {
                    "unit_id": u["unit_id"],
                    "symbol": u["symbol"],
                    "decision": "RESEARCH",
                    "reason": "실적 재료 확인 필요",
                    "ids": [a["id"] for a in u["originals"]],
                }
                for u in batch
            ]
        }

    audit = {"stocks": {lead["symbol"]: {} for lead in leads}, "errors": []}
    selected = await screen_all(leads, tmp_path, analyze, None, time.monotonic() + 1000, audit)
    assert len(selected) == 35  # No per-batch eight or total twenty cap.
    assert len(seen) == 105 and {a["id"] for u in seen for a in u["originals"]} == {
        a["id"] for lead in leads for a in lead["originals"]
    }
    skip = AsyncMock(side_effect=AssertionError("should use cache"))
    assert len(await screen_all(leads, tmp_path, skip, None, time.monotonic() + 1000, audit)) == 35
    skip.assert_not_awaited()
    monkeypatch.setattr("backend.app.us_research_coverage.BRIEFING_MODEL", "previous-model")
    seen.clear()
    assert len(await screen_all(leads, tmp_path, analyze, None, time.monotonic() + 1000, audit)) == 35
    assert len(seen) == 105  # Model changes invalidate every cached screening unit.
    monkeypatch.setattr("backend.app.us_research_coverage.BRIEFING_EFFORT", "medium")
    seen.clear()
    assert len(await screen_all(leads, tmp_path, analyze, None, time.monotonic() + 1000, audit)) == 35
    assert len(seen) == 105  # Effort changes also invalidate screening decisions.


async def test_missing_model_decision_is_pending_not_excluded(tmp_path):
    lead = {"symbol": "ABC", "originals": [article("ABC")]}
    audit = {"stocks": {"ABC": {}}, "errors": []}
    assert (
        await screen_all(
            [lead], tmp_path, AsyncMock(return_value={"decisions": []}), None, time.monotonic() + 1000, audit
        )
        == []
    )
    assert audit["stocks"]["ABC"]["status"] == "SCREEN_PENDING" and audit["errors"]
    assert not list(tmp_path.glob("screen-*.json"))


async def test_news_budget_does_not_count_cached_items_and_keeps_rss_disappeared_items(tmp_path, monkeypatch):
    import backend.app.us_sources as source

    monkeypatch.setattr(source, "SOURCES", (("companies", "test", "https://www.globenewswire.com/feed"),))
    items = [
        dict(
            id=f"us-{i}",
            url=f"https://www.globenewswire.com/item/{i}",
            title=f"Stock {i}",
            published_at=NOW.isoformat(),
            modified_at=None,
            source="test",
            kind="issuer_release",
            symbols=[f"S{i}"],
        )
        for i in range(205)
    ]
    monkeypatch.setattr(source, "feed_items", lambda *args: items)
    fetched = []

    def handler(request):
        if request.url.path == "/feed":
            return httpx.Response(200, content=b"feed")
        fetched.append(request.url.path)
        return httpx.Response(
            200, text='<div itemprop="articleBody">' + "Business activity. " * 25 + "</div>"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        first = await collect_us_news(tmp_path, now=NOW, http=http)
        assert first["original_count"] == 200 and first["omitted"] == 5
        items.clear()  # RSS rolls over; the five unfetched originals must survive.
        second = await collect_us_news(tmp_path, now=NOW, http=http)
    assert second["original_count"] == 205 and second["omitted"] == 0
    assert len(fetched) == 205


async def test_sec_network_budget_preserves_all_cached_and_pending_filings(tmp_path, monkeypatch):
    import backend.app.us_sec as sec

    monkeypatch.setattr(sec.asyncio, "sleep", AsyncMock())
    raw_index = "\n".join(
        f"{i}|Company {i}|8-K|2026-09-29|edgar/data/{i}/{i:010d}-26-000001.txt" for i in range(1, 6)
    ).encode()
    universe = {f"S{i}": {} for i in range(1, 6)}
    original_calls = []

    def handler(request):
        url = str(request.url)
        if "company_tickers_exchange" in url:
            return httpx.Response(
                200,
                json={
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": [[i, f"Company {i}", f"S{i}", "Nasdaq"] for i in range(1, 6)],
                },
            )
        if "company_tickers.json" in url:
            return httpx.Response(200, json={})
        if "master." in url:
            return httpx.Response(200, content=raw_index)
        if "browse-edgar" in url:
            return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>')
        original_calls.append(url)
        return httpx.Response(
            200,
            text="<ACCEPTANCE-DATETIME>20260929140000\n<DOCUMENT><TYPE>8-K\n<TEXT>Original issuer business report.</TEXT></DOCUMENT>",
        )

    start = datetime(2026, 9, 29, tzinfo=KST)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        first, _, c = await collect_sec(tmp_path, universe, start, NOW, http=http, max_originals=2)
        assert len(first) == 2 and c["omitted_originals"] == 3
        second, _, c = await collect_sec(tmp_path, universe, start, NOW, http=http, max_originals=2)
        assert len(second) == 4 and c["omitted_originals"] == 1
        third, _, c = await collect_sec(tmp_path, universe, start, NOW, http=http)
    assert len(third) == 5 and c["omitted_originals"] == 0
    assert len(original_calls) == 5
    assert read_json(tmp_path / "data/briefings/us/sec/pending-originals.json")["status"] == "COMPLETE"


@pytest.mark.parametrize("outage", [None, "prices", "financials", "slow_screen"])
@pytest.mark.parametrize("shared", [False, True])
async def test_pipeline_analyzes_more_than_twenty_and_accounts_for_every_stock(tmp_path, monkeypatch, outage, shared):
    import backend.app.us_briefing as briefing

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(briefing, "datetime", Clock)
    if outage == "slow_screen":
        from types import SimpleNamespace

        import backend.app.us_research_coverage as coverage
        clock = [100.0]
        monotonic = SimpleNamespace(monotonic=lambda: clock[0])
        monkeypatch.setattr(briefing, 'monotime', monotonic)
        monkeypatch.setattr(coverage, 'time', monotonic)
        original_screen = briefing.screen_all

        async def consume_entire_screen_budget(*args, **kwargs):
            result = await original_screen(*args, **kwargs)
            clock[0] = args[4] + 1
            return result

        monkeypatch.setattr(briefing, 'screen_all', consume_entire_screen_budget)
    universe = {f"S{i}": {"name": f"Company {i}"} for i in range(26)} | {"UNLINKED": {}, "NOEVENT": {}}
    originals = [article(f"S{i}") for i in range(26)]

    broker_options = {"runtime": object()} if shared else {}
    price_calls = []

    async def market(schedule, symbols=None, **kwargs):
        assert kwargs == broker_options
        price_calls.append(symbols)
        if symbols is not None and outage == "prices":
            raise TimeoutError()
        return (
            universe
            if symbols is None
            else {s: {"plan": {"status": "UNAVAILABLE", "reason": "미확인"}} for s in symbols}
        )

    monkeypatch.setattr(briefing, "collect_market", market)
    monkeypatch.setattr(briefing, "collect_us_news", AsyncMock(return_value={"failures": []}))
    monkeypatch.setattr(briefing, "collect_macro_sources", AsyncMock(return_value={"sources": {}}))
    macro = {**article("POLICY"), "kind": "policy", "source": "연준 통화정책",
             "content_scope": "FULL_TEXT", "evidence_period": "BACKGROUND"}
    monkeypatch.setattr(briefing, "market_originals", lambda *args: [macro])
    monkeypatch.setattr(
        briefing,
        "collect_sec",
        AsyncMock(return_value=(originals, {str(i): [f"S{i}"] for i in range(26)} | {"99": ["NOEVENT"]}, {})),
    )
    monkeypatch.setattr(briefing, "archived_articles", lambda *args, **kwargs: [])
    monkeypatch.setattr(briefing, "collect_financials", AsyncMock(return_value={}, side_effect=TimeoutError() if outage == "financials" else None))
    calls = []

    async def analyze(prompt, schema, **kwargs):
        calls.append(schema)
        data = json.loads(prompt.split("\n", 1)[1])
        if "points" in schema["properties"]:
            return {"points": [{"reference": macro["id"], "excerpt": macro["text"][:60],
                                "text": "공식 발표의 정책 배경을 확인했습니다."}]}
        if "decisions" in schema["properties"]:
            return {
                "decisions": [
                    {
                        "unit_id": u["unit_id"],
                        "symbol": u["symbol"],
                        "decision": "RESEARCH",
                        "reason": "새 재료",
                        "ids": [u["originals"][0]["id"]],
                    }
                    for u in data
                ]
            }
        return {
            "market_summary": "근거 없음",
            "market_ids": [],
            "stocks": [
                {
                    "symbol": p["symbol"],
                    "ids": [p["originals"][0]["id"]],
                    "action": "관망",
                    "facts": ["확인 필요"],
                    **{
                        k: "근거 확인 필요"
                        for k in (
                            "conclusion",
                            "impact",
                            "financial_read",
                            "priced_in",
                            "risk",
                            "invalidation",
                            "next_check",
                        )
                    },
                    "catalyst": {"level": "unknown", "reference": "", "excerpt": "", "reason": "미확인"},
                    "risk_assessment": {
                        "level": "unknown",
                        "reference": "",
                        "excerpt": "",
                        "reason": "미확인",
                    },
                }
                for p in data["packets"]
            ],
        }

    monkeypatch.setattr(briefing, "analyze_json", analyze)
    work = tmp_path / "work"
    work.mkdir()
    result = await briefing.prepare_us(tmp_path, work, now=NOW, **broker_options)
    assert price_calls[0] is None and any(value is not None for value in price_calls)
    assert result["report"]["coverage"]["reviewed_count"] == 26
    assert result["report"]["market_ids"] == [macro["id"]]
    assert result["report"]["stocks"] == []  # Unrated analyses remain in the audit, never recommendations.
    audit = read_json(tmp_path / "data/briefings/us/2026-09-30/coverage-audit.json")
    assert len(audit["stocks"]) == 28
    assert audit["counts"]["ANALYZED_NOT_FEATURED"] == 26
    assert all(audit["stocks"][f"S{i}"]["not_featured_reason"] == "BELOW_MINIMUM_STARS_OR_UNRATED" for i in range(26))
    assert audit["stocks"]["UNLINKED"]["status"] == "MAPPING_PENDING"
    assert audit["stocks"]["NOEVENT"]["status"] == "NO_LINKED_MATERIAL"
    assert result["report"]["coverage"]["pending_candidates"] == 0
    hidden = next(
        symbol for symbol, row in audit["stocks"].items() if row["status"] == "ANALYZED_NOT_FEATURED"
    )
    text = briefing.briefing_text(tmp_path / "data/discord", NOW, hidden)
    assert hidden in text and "추가 분석 종목" in text
    assert "SEC 종목 연결이 미확인" in briefing.briefing_text(tmp_path / "data/discord", NOW, "UNLINKED")
    before = len(calls)
    again = await briefing.prepare_us(tmp_path, work, now=NOW, **broker_options)
    assert again["report"]["market_points"] == result["report"]["market_points"]
    assert again["report"]["market_analysis_status"] == "READY"
    assert len(calls) == before


async def test_large_sec_bundle_downloads_primary_and_ex99_but_not_graphics(monkeypatch):
    from backend.app.us_sec import filing_document_bundle

    monkeypatch.setattr("backend.app.us_sec.asyncio.sleep", AsyncMock())
    filing = dict(
        cik="10",
        accession="0000000010-26-000001",
        form="8-K",
        symbols=["ABC"],
        filing_date="2026-09-29",
        url="https://www.sec.gov/Archives/edgar/data/10/0000000010-26-000001.txt",
    )
    folder = "/Archives/edgar/data/10/000000001026000001/"
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("index.html"):
            return httpx.Response(
                200,
                text="<div>Accepted</div><div>2026-09-29 14:00:00</div><table>"
                + "".join(
                    f'<tr><td>1</td><td>document</td><td><a href="{folder}{name}">file</a></td><td>{kind}</td></tr>'
                    for name, kind in [
                        ("main.htm", "8-K"),
                        ("results.htm", "EX-99.1"),
                        ("image.jpg", "GRAPHIC"),
                    ]
                )
                + "</table>",
            )
        return httpx.Response(200, text="<html><p>Issuer financial results from original filing.</p></html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        output, bundle = await filing_document_bundle(http, filing, NOW)
    assert output["raw_format"] == "DOCUMENT_BUNDLE_JSON" and len(output["document_urls"]) == 2
    assert len(calls) == 3 and not any("jpg" in p for p in calls)
    assert json.loads(bundle)["documents"][1]["type"] == "EX-99.1"


async def test_large_bundle_refuses_foreign_document_url(monkeypatch):
    from backend.app.us_sec import filing_document_bundle

    monkeypatch.setattr("backend.app.us_sec.asyncio.sleep", AsyncMock())
    filing = dict(
        cik="10",
        accession="0000000010-26-000001",
        form="8-K",
        symbols=["ABC"],
        filing_date="2026-09-29",
        url="https://www.sec.gov/Archives/edgar/data/10/file.txt",
    )

    def handler(request):
        return httpx.Response(
            200,
            text="<div>Accepted</div><div>2026-09-29 14:00:00</div><table><tr>"
            '<td>1</td><td>doc</td><td><a href="https://example.com/bad">bad</a></td><td>8-K</td></tr></table>',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(ValueError, match="DOCUMENT_URL_INVALID"):
            await filing_document_bundle(http, filing, NOW)


def test_screening_cannot_consume_deep_analysis_budget():
    from backend.app.us_research_coverage import screening_deadline
    assert screening_deadline(1100, now=100) == 340
    assert screening_deadline(300, now=100) == 150
    assert screening_deadline(1100, now=100, resume=True) == 340
