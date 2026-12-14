import pytest

from backend.app.korean_universe import normalize_universe


def test_universe_keeps_both_markets_and_alphanumeric_codes():
    pages = {"KOSPI": [{"symbol": "005930", "name": "삼성전자",
                        "securityType": "STOCK", "isCommonShare": True}],
             "KOSDAQ": [{"symbol": "0035S0", "name": "빅웨이브로보틱스",
                         "securityType": "STOCK", "isCommonShare": True}]}
    result = normalize_universe(pages, captured_at="2026-09-29T08:00:00+09:00")
    assert result["counts"] == {"KOSPI": 1, "KOSDAQ": 1}
    assert [row["code"] for row in result["stocks"]] == ["005930", "0035S0"]
    assert result["status"] == "UNIVERSE_ONLY_NO_RECOMMENDATIONS"


def test_universe_rejects_duplicates_across_markets():
    row = {"symbol": "005930", "name": "종목", "securityType": "STOCK", "isCommonShare": True}
    with pytest.raises(ValueError, match="UNIVERSE_RESPONSE_INVALID"):
        normalize_universe({"KOSPI": [row], "KOSDAQ": [row]},
                           captured_at="2026-09-29T08:00:00+09:00")
