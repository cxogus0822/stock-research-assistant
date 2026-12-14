import pytest

from backend.app.korean_discovery import discover_filings


def test_both_markets_no_whitelist_and_cutoff_never_uses_receipt_date():
    rows = [
        {"code": "308430", "market": "KOSDAQ", "rcept_no": "20260928999999",
         "published_date": "20260929", "published_at": "2026-09-29T07:38:00+09:00", "title": "임상 승인"},
        {"code": "036530", "market": "KOSPI", "rcept_no": "b", "published_date": "20260928", "title": "주식 소각 결정"},
        {"code": "000001", "market": "KOSDAQ", "rcept_no": "c", "published_date": "20260929", "title": "공급계약"},
        {"code": "000002", "market": "KOSPI", "rcept_no": "d", "published_date": "20260929",
         "published_at": "2026-09-29T08:31:00+09:00", "title": "공급계약"},
        {"code": "000003", "market": "KOSDAQ", "rcept_no": "e", "published_date": "20260928", "title": "유상증자"},
    ]
    result = discover_filings(rows, information_cutoff="2026-09-29T08:30:00+09:00")
    assert result["filing_count"] == 3
    assert {r["code"] for r in result["candidates"]} == {"308430", "036530"}
    assert result["risks"][0]["code"] == "000003"
    assert len(result["withheld"]) == 2
    with pytest.raises(ValueError, match="DUPLICATE"):
        discover_filings(rows + [rows[0]], information_cutoff="2026-09-29T08:30:00+09:00")
