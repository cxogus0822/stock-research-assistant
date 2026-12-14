from datetime import datetime, timedelta, timezone

import pytest

from backend.app.korean_briefing import assess_snapshot
from backend.app.korean_purchase_review import purchase_review

NOW = datetime(2026, 9, 29, 2, tzinfo=timezone.utc)


def inputs():
    request = {"user_id": "owner", "channel_id": "private", "code": "005930", "quantity": 2}
    briefing = {"review_status": "VERIFIED", "prepared_at": (NOW - timedelta(hours=1)).isoformat(),
                "candidates": [{"code": "005930", "name": "검증 종목", "rating": 4, "risk_status": "CLEAR"}]}
    quote = {"code": "005930", "currency": "KRW", "session_status": "OPEN", "price": 10000,
             "quote_at": (NOW - timedelta(seconds=5)).isoformat(), "cash_buying_power_krw": 100000}
    return request, briefing, quote


def review(request, briefing, quote):
    return purchase_review(request, briefing, quote, owner_id="owner", channel_id="private",
                           now=NOW, max_order_krw=50000)


def test_valid_request_is_only_a_review():
    result = review(*inputs())
    assert result["status"] == "REVIEW_ONLY"
    assert result["estimated_amount_krw"] == "20000"
    assert "주문은 아직 하지 않았습니다" in result["message"]


def test_alphanumeric_kosdaq_code_can_be_reviewed_without_ordering():
    request, briefing, quote = inputs()
    request["code"] = briefing["candidates"][0]["code"] = quote["code"] = "0035S0"
    result = review(request, briefing, quote)
    assert result["code"] == "0035S0" and result["status"] == "REVIEW_ONLY"


@pytest.mark.parametrize("change,error", [
    (lambda r, b, q: r.update(user_id="other"), "UNAUTHORIZED_DISCORD_CONTEXT"),
    (lambda r, b, q: r.update(channel_id="public"), "UNAUTHORIZED_DISCORD_CONTEXT"),
    (lambda r, b, q: r.update(quantity=True), "INVALID_QUANTITY"),
    (lambda r, b, q: r.update(quantity=21), "INVALID_QUANTITY"),
    (lambda r, b, q: b.update(review_status="DRAFT"), "CANDIDATE_NOT_REVIEWED"),
    (lambda r, b, q: b["candidates"][0].update(rating=None), "CANDIDATE_NOT_REVIEWED"),
    (lambda r, b, q: b["candidates"][0].update(name="@everyone"), "INVALID_CANDIDATE_NAME"),
    (lambda r, b, q: q.update(quote_at=(NOW - timedelta(minutes=2)).isoformat()), "QUOTE_STALE"),
    (lambda r, b, q: q.update(session_status="CLOSED"), "QUOTE_NOT_TRADABLE"),
    (lambda r, b, q: q.update(price=30000), "ORDER_LIMIT_EXCEEDED"),
    (lambda r, b, q: q.update(cash_buying_power_krw=10000), "CASH_INSUFFICIENT"),
])
def test_rejects_unverified_or_unsafe_purchase(change, error):
    request, briefing, quote = inputs()
    change(request, briefing, quote)
    with pytest.raises(ValueError, match=error):
        review(request, briefing, quote)


def test_current_unreviewed_technical_report_cannot_create_purchase_review():
    request, _, quote = inputs()
    current = assess_snapshot({"schema_version": 1, "source": {"name": "검증용", "url": "https://example.org"},
                               "captured_at": "2026-09-29T08:00:00+09:00", "price_basis": "adjusted",
                               "instruments": [{"code": "005930", "name": "검증 종목",
                                                "bars": [{"date": "2026-09-28", "close": 10000}]}]},
                              as_of="2026-09-29")
    with pytest.raises(ValueError, match="CANDIDATE_NOT_REVIEWED"):
        review(request, current, quote)
