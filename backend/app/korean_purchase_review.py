"""Discord purchase request review, isolated from every broker write path.

This produces an informational preview only. It neither accepts confirmation
nor imports the trading engine or a broker client.
"""

import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

CODE = re.compile(r"[0-9A-Z]{6}\Z")
NAME = re.compile(r"[\w ()·.\-]{1,80}\Z")


def _money(value):
    if isinstance(value, bool):
        raise ValueError("INVALID_MONEY")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("INVALID_MONEY") from None
    if not amount.is_finite() or amount <= 0:
        raise ValueError("INVALID_MONEY")
    return amount


def _instant(value):
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    except ValueError:
        parsed = None
    if not isinstance(parsed, datetime) or parsed.tzinfo is None:
        raise ValueError("INVALID_TIME")
    return parsed


def purchase_review(request, briefing, quote, *, owner_id, channel_id, now, max_order_krw):
    """Check a verified Discord command against reviewed data and a fresh quote.

    The transport must authenticate the Discord interaction before calling this
    function. No output from this function is authorization to place an order.
    """
    if request.get("user_id") != owner_id or request.get("channel_id") != channel_id:
        raise ValueError("UNAUTHORIZED_DISCORD_CONTEXT")
    code, quantity = request.get("code"), request.get("quantity")
    if not isinstance(code, str) or not CODE.fullmatch(code):
        raise ValueError("INVALID_CODE")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 20:
        raise ValueError("INVALID_QUANTITY")
    candidates = briefing.get("candidates", [])
    matching = [row for row in candidates if row.get("code") == code]
    if (briefing.get("review_status") != "VERIFIED" or len(matching) != 1
            or matching[0].get("rating") not in (4, 5)
            or matching[0].get("risk_status") != "CLEAR"):
        raise ValueError("CANDIDATE_NOT_REVIEWED")
    name = matching[0].get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("INVALID_CANDIDATE_NAME")
    checked_at = _instant(now)
    prepared_at = _instant(briefing.get("prepared_at"))
    if prepared_at > checked_at or checked_at - prepared_at > timedelta(hours=24):
        raise ValueError("BRIEFING_STALE")
    if quote.get("code") != code or quote.get("currency") != "KRW" or quote.get("session_status") != "OPEN":
        raise ValueError("QUOTE_NOT_TRADABLE")
    quote_at = _instant(quote.get("quote_at"))
    if quote_at > checked_at or checked_at - quote_at > timedelta(seconds=30):
        raise ValueError("QUOTE_STALE")
    reference_price = _money(quote.get("price"))
    estimated_amount = reference_price * quantity
    if estimated_amount > _money(max_order_krw):
        raise ValueError("ORDER_LIMIT_EXCEEDED")
    if estimated_amount > _money(quote.get("cash_buying_power_krw")):
        raise ValueError("CASH_INSUFFICIENT")
    return {
        "status": "REVIEW_ONLY", "code": code, "name": name,
        "quantity": quantity, "quote_at": quote_at.isoformat(),
        "reference_price_krw": str(reference_price),
        "estimated_amount_krw": str(estimated_amount),
        "message": (f"매수 검토 · {name}({code}) {quantity}주\n"
                    f"참고 시세 {reference_price:,}원 · 예상 금액 {estimated_amount:,}원\n"
                    "호가·수수료·체결 가격은 달라질 수 있습니다. 주문은 아직 하지 않았습니다."),
    }
