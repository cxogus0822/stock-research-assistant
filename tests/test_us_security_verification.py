from collections import Counter
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.app.discord_commands import read_json
from backend.app.us_bank_sources import NY, article, collect_bank_sources, listed_documents
from backend.app.us_security_registry import (
    coverage_counts,
    registry,
    research_exclusions,
    verified_securities,
)

NOW = datetime(2026, 9, 30, 12, tzinfo=NY)


def universe(*symbols):
    return {s: {"isinCode": registry()[s]["isin"], "name": registry()[s]["name"]} for s in symbols}


def test_verified_identities_are_isin_bound_and_not_backdated():
    data = registry()
    assert len(data) == 33
    assert Counter(r["status"] for r in data.values()) == {
        "DELISTED": 22,
        "SUSPENDED": 3,
        "BANK_REGULATOR": 7,
        "PREFERRED": 1,
    }
    assert all(r["sources"] and r["reason"] for r in data.values())
    assert verified_securities(universe("EA"), NOW)["EA"]["cik"] == "712515"
    assert not verified_securities({"EA": {"isinCode": "NEW_SECURITY"}}, NOW)
    assert not verified_securities(universe("EA"), NOW - timedelta(days=1))
    assert data["HIFS"]["cik"] is None  # Its SEC ownership filer is NOT the bank's issuer-report route.
    assert data["ATAI"]["cik"] == "2081043"
    assert data["PNFP-C"]["research_eligible"] is False
    assert "LILAP" in research_exclusions({"LILAP": {"name": "리버티 우선주 A"}}, {})
    assert not research_exclusions({"ABC": {"name": "보통주"}}, {})


def test_resolved_bank_and_excluded_are_not_identity_unknown():
    stocks = {
        "HIFS": {"sec_mapped": False, "security_verification": registry()["HIFS"]},
        "EA": {"sec_mapped": True, "security_verification": registry()["EA"]},
        "NEW": {"sec_mapped": False},
    }
    assert coverage_counts(stocks) == {"unresolved": 1, "banks": 1, "excluded": 1}


def test_bank_documents_keep_unknown_publication_date_and_correct_issuer_links():
    raw = b"""<table><tr data-href="pdf/Report Q2.pdf"><td>Quarterly Report</td><td>10-Q</td><td>August 12, 2026</td></tr>
    <tr data-href="https://unrelated.example/fake.pdf"><td>10-Q 2026</td></tr>
    <tr><td>2026</td><td><a href="/assets/2026/08/Form-10-Q-Q22026.pdf">10Q</a></td></tr></table>"""
    docs = listed_documents(raw, "https://summitstatebank.com/investors-documents.php", 2026)
    assert docs[0]["date"] == "2026-08-12"
    assert docs[0]["url"].endswith("Report%20Q2.pdf")
    assert not any("unrelated" in d["url"] for d in docs)
    prior_year = b'<table><tr><td>2025</td><td><a href="/assets/2026/03/2025_10K.pdf">10K</a></td></tr></table>'
    assert len(listed_documents(prior_year, "https://www.hinghamsavings.com/investor-materials", 2026)) == 1
    row = article("HIFS", {"url": "https://www.hinghamsavings.com/a.pdf", "title": "10Q"}, "body", NOW)
    assert row["published_at"] is None and row["date_precision"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_bank_official_release_collection_and_failure_accounting(tmp_path):
    def handle(request):
        assert request.url.host == "frba.q4ir.com"
        return httpx.Response(
            200,
            json={
                "GetPressReleaseListResult": [
                    {
                        "Headline": "First Bank results",
                        "PressReleaseDate": "09/29/2026 16:00:00",
                        "LinkToDetailPage": "/news/results",
                        "Body": "<p>" + "Verified bank result. " * 20 + "</p>",
                    },
                    {
                        "Headline": "Future result",
                        "PressReleaseDate": "10/01/2026 16:00:00",
                        "LinkToDetailPage": "/news/future",
                        "Body": "Future " * 100,
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        rows, report = await collect_bank_sources(
            tmp_path, universe("FRBA"), NOW - timedelta(days=2), NOW, http=http
        )
    assert len(rows) == 1 and rows[0]["symbols"] == ["FRBA"]
    assert report["banks"]["FRBA"]["status"] == "CHECKED"
    assert read_json(tmp_path / "data/briefings/us/banks/FRBA/context.json")["source_documents"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as http:
        _, report = await collect_bank_sources(
            tmp_path, universe("FRBA"), NOW - timedelta(days=2), NOW, http=http
        )
    assert report["pending_symbols"] == ["FRBA"]
    assert report["banks"]["FRBA"]["status"] == "SOURCE_PENDING"


@pytest.mark.asyncio
async def test_pipeline_retains_bank_but_does_not_analyze_delisted_common_stock(tmp_path, monkeypatch):
    import backend.app.us_briefing as b

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(b, "datetime", Clock)
    monkeypatch.setattr(b, "collect_market", AsyncMock(return_value=universe("EA", "FRBA")))
    monkeypatch.setattr(b, "collect_us_news", AsyncMock(return_value={"failures": []}))
    monkeypatch.setattr(b, "collect_macro_sources", AsyncMock(return_value={"sources": {}}))
    old = {
        "id": "old-ea",
        "symbols": ["EA"],
        "title": "EA",
        "text": "Acquired",
        "published_at": NOW.isoformat(),
        "kind": "sec_filing",
    }
    monkeypatch.setattr(b, "collect_sec", AsyncMock(return_value=([old], {"712515": ["EA"]}, {})))
    monkeypatch.setattr(b, "collect_bank_sources", AsyncMock(return_value=([], {"pending_symbols": []})))
    monkeypatch.setattr(b, "archived_articles", lambda *a, **kw: [])
    analyze = AsyncMock()
    monkeypatch.setattr(b, "analyze_json", analyze)
    work = tmp_path / "work"
    work.mkdir()
    result = await b.prepare_us(tmp_path, work, now=NOW)
    assert result["report"]["coverage"]["unmapped_symbols"] == 0
    audit = read_json(tmp_path / "data/briefings/us/2026-09-30/coverage-audit.json")
    assert audit["stocks"]["EA"]["status"] == "VERIFIED_EXCLUDED"
    assert audit["stocks"]["FRBA"]["status"] == "BANK_REGULATOR"
    analyze.assert_not_called()
    text = b.briefing_text(tmp_path / "data/discord", NOW, "EA")
    assert "상장폐지" in text and "sec.gov" in text
