from datetime import datetime, timezone

import pytest

from backend.app.korean_briefing import assess_snapshot
from backend.app.korean_market_data import (
    collect_daily_candles,
    merge_candidate_rankings,
    normalize_market_snapshot,
)

CAPTURED = datetime(2026, 9, 29, 8, tzinfo=timezone.utc).isoformat()


def market_input():
    ranking = {"rankedAt": "2026-09-28T15:30:00+09:00", "rankings": [
        {"rank": 1, "symbol": "005930", "currency": "KRW", "tradingAmount": "10000000"}]}
    stocks = [{"symbol": "005930", "name": "검증 종목", "currency": "KRW", "market": "KOSPI",
               "status": "ACTIVE", "securityType": "STOCK", "isCommonShare": True,
               "koreanMarketDetail": {"krxTradingSuspended": False}}]
    candles = {"005930": {"candles": [{"timestamp": "2026-09-28T00:00:00+09:00",
                                          "closePrice": "10000", "currency": "KRW"}]}}
    warnings = {"005930": []}
    calendar = {"today": {"date": "2026-09-29"}}
    return ranking, stocks, candles, warnings, calendar


def test_normalizes_official_market_shapes_without_rating():
    snapshot = normalize_market_snapshot(*market_input(), captured_at=CAPTURED)
    assert snapshot["price_basis"] == "adjusted"
    assert snapshot["market_evidence"][0]["stock_status"] == "ACTIVE"
    report = assess_snapshot(snapshot, as_of="2026-09-29")
    assert report["overall_status"] == "평가 보류"
    assert report["instruments"][0]["rating"] is None


def test_kosdaq_common_share_is_equally_eligible():
    values = market_input()
    values[1][0]["market"] = "KOSDAQ"
    snapshot = normalize_market_snapshot(*values, captured_at=CAPTURED)
    assert snapshot["instruments"][0]["code"] == "005930"


def test_kosdaq_alphanumeric_ipo_symbol_is_not_dropped():
    ranking, stocks, candles, warnings, calendar = market_input()
    ranking["rankings"][0]["symbol"] = "0035S0"
    stocks[0].update(symbol="0035S0", market="KOSDAQ")
    stocks[0]["listDate"] = "2026-09-29"
    candles["0035S0"] = candles.pop("005930")
    warnings["0035S0"] = warnings.pop("005930")
    snapshot = normalize_market_snapshot(ranking, stocks, candles, warnings, calendar, captured_at=CAPTURED)
    assert snapshot["instruments"][0]["code"] == "0035S0"
    report = assess_snapshot(snapshot, as_of="2026-09-29")
    assert report["instruments"][0]["rating"] is None
    assert report["new_listing_observation"] == ["0035S0"]


def test_gainers_lane_includes_a_stock_outside_top_twenty_turnover():
    amount = {"rankedAt": "2026-09-29T11:00:00+09:00", "rankings": [
        {"rank": i, "symbol": f"{i:06d}", "currency": "KRW"} for i in range(1, 41)]}
    gainers = {"rankedAt": "2026-09-29T11:00:01+09:00", "rankings": [
        {"rank": i, "symbol": "000037" if i == 9 else f"{i + 100:06d}", "currency": "KRW"}
        for i in range(1, 21)]}
    merged = merge_candidate_rankings(amount, gainers, 20)
    first_twenty = merged["rankings"][:20]
    target = next(row for row in first_twenty if row["symbol"] == "000037")
    assert {source["type"] for source in target["selection_sources"]} == {
        "MARKET_TRADING_AMOUNT", "TOP_GAINERS"}
    assert target["selection_type"] == "TOP_GAINERS"


@pytest.mark.asyncio
async def test_second_candle_page_deduplicates_inclusive_boundary():
    class Client:
        def __init__(self):
            self.calls = []

        async def get(self, path, params):
            self.calls.append((path, params))
            if len(self.calls) == 1:
                return {"candles": [{"timestamp": "new"}, {"timestamp": "boundary"}],
                        "nextBefore": "boundary"}
            return {"candles": [{"timestamp": "boundary"}, {"timestamp": "old"}]}

    client = Client()
    page = await collect_daily_candles(client, "005930")
    assert [row["timestamp"] for row in page["candles"]] == ["new", "boundary", "old"]
    assert client.calls[0][1]["count"] == 200
    assert client.calls[1][1]["before"] == "boundary"


@pytest.mark.parametrize("change,error", [
    (lambda r, s, c, w, d: r["rankings"][0].update(symbol="AAPL"), "RANKING_RESPONSE_INVALID"),
    (lambda r, s, c, w, d: s[0].update(currency="USD"), "NOT_KOREAN_EQUITY"),
    (lambda r, s, c, w, d: s[0].update(securityType="ETF"), "INELIGIBLE_STOCK"),
    (lambda r, s, c, w, d: w["005930"].append({"warningType": "INVESTMENT_RISK"}), "INELIGIBLE_STOCK"),
    (lambda r, s, c, w, d: c["005930"]["candles"][0].update(currency="USD"), "CANDLE_RESPONSE_INVALID"),
    (lambda r, s, c, w, d: c["005930"]["candles"].append(c["005930"]["candles"][0].copy()), "DUPLICATE_SESSION"),
])
def test_bad_market_data_fails_closed(change, error):
    values = market_input()
    change(*values)
    with pytest.raises(ValueError, match=error):
        normalize_market_snapshot(*values, captured_at=CAPTURED)
