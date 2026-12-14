"""Fresh official GET-only snapshots for owner-requested Korean order previews."""

from datetime import datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from backend.app.broker_runtime import BrokerBusy, broker_session
from backend.app.config import Settings
from backend.app.korean_purchase_review import CODE
from backend.app.korean_research import KST, instant, safe_text
from backend.app.order_quotes import read_fresh_quotes
from backend.app.toss import TossClient


def money(value, *, zero=False):
    try:
        if isinstance(value, bool):
            raise ValueError("INVALID_AMOUNT")
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or (not zero and result == 0) or result > 10**15:
            raise ValueError("INVALID_AMOUNT")
        return result
    except InvalidOperation:
        raise ValueError("INVALID_AMOUNT") from None


def validate_input(code, quantity, limit, *, allow_automatic=False):
    code = code.strip().upper() if isinstance(code, str) else ""
    if not CODE.fullmatch(code) or type(quantity) is not int or not 1 <= quantity <= 20:
        raise ValueError("INVALID_ORDER_INPUT")
    if limit is None and allow_automatic:
        return code, quantity, None
    price = money(limit)
    if price != price.to_integral_value():
        raise ValueError("INTEGER_KRW_REQUIRED")
    tick = next(unit for ceiling, unit in ((2000, 1), (5000, 5), (20000, 10), (50000, 50),
                                          (200000, 100), (500000, 500), (10**16, 1000)) if price < ceiling)
    if price % tick:
        raise ValueError("INVALID_TICK_SIZE")
    return code, quantity, str(price.to_integral_value())


def reference_limit(snapshot, code, quantity, *, now):
    """Current best offer for an explicit preview, not a valuation or buy signal."""
    book = snapshot["book"]
    if book.get("currency") != "KRW" or not 0 <= (now - instant(book["timestamp"])).total_seconds() <= 30:
        raise ValueError("REFERENCE_QUOTE_UNAVAILABLE")
    asks = [money(a["price"]) for a in book["asks"] if money(a["volume"], zero=True) > 0]
    bids = [money(b["price"]) for b in book["bids"] if money(b["volume"], zero=True) > 0]
    if not asks or not bids or max(bids) >= min(asks):
        raise ValueError("REFERENCE_QUOTE_UNAVAILABLE")
    return validate_input(code, quantity, min(asks))[2]


async def read_snapshot(code, *, client_factory=TossClient, runtime=None):
    if not isinstance(code, str) or not CODE.fullmatch(code):
        raise ValueError("INVALID_CODE")
    settings = Settings()
    if not settings.dry_run or settings.data_source != "toss":
        raise ValueError("READ_ONLY_CONFIGURATION_REQUIRED")
    try:
        async with broker_session(settings, runtime=runtime, client_factory=client_factory,
                                  priority="foreground") as client:
            return await snapshot_from_client(client, code)
    except BrokerBusy:
        if runtime is not None:
            raise
        raise ValueError("BROKER_BUSY") from None


async def snapshot_from_client(client, code):
    """Read a snapshot while the caller owns the shared token lock."""
    stock = await client.get("stocks", {"symbols": code})
    if len(stock) != 1 or stock[0].get("symbol") != code:
        raise ValueError("STOCK_NOT_FOUND")
    calendar = await client.get("market-calendar/KR", {"date": datetime.now(KST).date().isoformat()})
    warnings = await client.get(f"stocks/{code}/warnings")
    commissions = await client.get("commissions", account=True)
    limits = await client.get("price-limits", {"symbol": code})
    quotes = await read_fresh_quotes(client, code, currency='KRW')
    return {"stock": stock[0], "calendar": calendar, "warnings": warnings, "commissions": commissions,
            "limits": limits, **quotes,
            "captured_at": datetime.now(KST).isoformat(), "source": "TOSS_READ_ONLY"}


def preview(snapshot, code, quantity, limit, *, now, max_amount=1_000_000):
    code, quantity, limit = validate_input(code, quantity, limit)
    s = snapshot["stock"]
    if (s.get("symbol") != code or s.get("market") not in ("KOSPI", "KOSDAQ") or s.get("currency") != "KRW"
            or s.get("status") != "ACTIVE" or s.get("securityType") != "STOCK" or s.get("isCommonShare") is not True):
        raise ValueError("UNSUPPORTED_STOCK")
    today = now.astimezone(KST).date().isoformat()
    if snapshot["calendar"]["today"]["date"] != today:
        raise ValueError("CALENDAR_STALE")
    if len(snapshot["prices"]) != 1 or snapshot["prices"][0].get("symbol") != code:
        raise ValueError("QUOTE_MISMATCH")
    price = snapshot["prices"][0]
    book, cash, limits = (snapshot[k] for k in ("book", "cash", "limits"))
    if any(v.get("currency") != "KRW" for v in (price, book, cash, limits)):
        raise ValueError("CURRENCY_MISMATCH")
    blockers = []
    for label, at in (("시세", price["timestamp"]), ("호가", book["timestamp"]), ("주문 가능 금액", snapshot["cash_at"])):
        age = (now - instant(at)).total_seconds()
        if not 0 <= age <= 30:
            stamp = instant(at).strftime('%m/%d %H:%M:%S KST')
            action = '자동 재조회 후에도' if snapshot.get('quote_reads', 1) > 1 else '자동 조회 후'
            reason = '제공값 갱신 지연' if age > 30 else '제공 시각 불일치 · 갱신 확인 필요'
            blockers.append(f'{label} {action} {reason} · 마지막 제공 {stamp}')
    if instant(limits["timestamp"]).astimezone(KST).date().isoformat() != today or instant(limits["timestamp"]) > now:
        blockers.append("상·하한가 갱신 필요")
    session = (snapshot["calendar"]["today"].get("integrated") or {}).get("regularMarket")
    closes = None
    if session:
        closes = session.get("singlePriceAuctionStartTime") or session["endTime"]
    if not session or not instant(session["startTime"]) <= now < instant(closes):
        blockers.append("정규장 접속매매 시간 외")
    detail = s.get("koreanMarketDetail") or {}
    if detail.get("liquidationTrading") is not False or detail.get("krxTradingSuspended") is not False:
        blockers.append("정리매매·거래정지 또는 상태 미확인")
    if detail.get("nxtSupported") and detail.get("nxtTradingSuspended") is not False:
        blockers.append("대체거래소 거래정지 또는 상태 미확인")
    for warning in snapshot["warnings"]:
        if (not warning.get("startDate") or warning["startDate"] <= today) and (not warning.get("endDate") or warning["endDate"] >= today):
            blockers.append("거래 유의사항: " + safe_text(warning.get("warningType", "확인 필요"), 50))
    rates = [money(c["commissionRate"], zero=True) for c in snapshot["commissions"]
             if c.get("marketCountry") == "KR" and (not c.get("startDate") or c["startDate"] <= today)
             and (not c.get("endDate") or c["endDate"] >= today)]
    if not rates or max(rates) > Decimal("0.1"):
        raise ValueError("COMMISSION_UNAVAILABLE")
    amount = money(limit) * quantity
    fee = (amount * max(rates)).to_integral_value(rounding=ROUND_CEILING)
    required = amount + fee
    cash_amount = money(cash["cashBuyingPower"], zero=True)
    if required > money(max_amount):
        blockers.append("모의 검증 한도 1회 100만원 초과")
    if required > cash_amount:
        blockers.append("현금 주문 가능 금액 부족")
    if not money(limits["lowerLimitPrice"]) <= money(limit) <= money(limits["upperLimitPrice"]):
        blockers.append("당일 상·하한가 범위 밖")
    asks = [(money(a["price"]), money(a["volume"], zero=True)) for a in book["asks"] if money(a["volume"], zero=True) > 0]
    bids = [money(b["price"]) for b in book["bids"] if money(b["volume"], zero=True) > 0]
    ask, available = min(asks) if asks else (None, Decimal(0))
    if ask is None or not bids or max(bids) >= ask:
        blockers.append("정상 호가 확인 필요")
    return {"code": code, "name": safe_text(s["name"], 80), "quantity": quantity, "limit": limit,
            "price": str(money(price["lastPrice"])), "quote_at": price["timestamp"], "book_at": book["timestamp"],
            "cash_at": snapshot["cash_at"], "cash": str(cash_amount), "amount": str(amount), "fee": str(fee),
            "required": str(required), "ask": str(ask) if ask else None, "ask_quantity": int(available),
            "session_end": closes, "checked_at": now.isoformat(), "blockers": blockers,
            "mode": "LOCAL_SIMULATION", "executable": False,
            "quote_reads": snapshot.get("quote_reads", 1), "quote_requested_at": snapshot.get("quote_requested_at")}
