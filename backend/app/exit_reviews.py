"""Owner-approved sell reviews for existing whole-share holdings.

Research and notification never place orders. A single Discord button may
submit one DAY limit sell after a fresh broker/account/market check. Unknown
submissions remain unknown and are never retried.
"""

import fcntl
import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.briefing_ai import STRING, analyze_json, object_schema
from backend.app.analysis_provider import SETTINGS as ANALYSIS_SETTINGS
from backend.app.discord_commands import read_json
from backend.app.korean_manual_broker import (
    DispatchRejected,
    ManualBroker,
    OrderRejected,
    OrderUncertain,
    account_fingerprint,
    order_id,
)
from backend.app.korean_manual_orders import persist
from backend.app.korean_order_preview import money
from backend.app.korean_order_preview import validate_input as validate_kr_limit
from backend.app.korean_research import KST, instant, safe_text
from backend.app.us_manual_orders import validate_input as validate_us_limit

NY = ZoneInfo("America/New_York")
SYMBOL = re.compile(r"(?:[A-Z][A-Z0-9.\-]{0,14}|[0-9A-Z]{6})\Z")
REVIEW_ID = re.compile(r"[a-f0-9]{16}\Z")
PLAN_SCHEMA = object_schema({
    "plans": {"type": "array", "maxItems": 30, "items": object_schema({
        "symbol": STRING,
        "decision": {"type": "string", "enum": ["WATCH", "SELL_REVIEW"]},
        "direction": {"type": "string", "enum": ["AT_OR_ABOVE", "AT_OR_BELOW"]},
        "trigger_price": {"type": "number", "exclusiveMinimum": 0},
        "reason": STRING,
        "basis": STRING,
    })},
})


def load_controls(directory):
    path = Path(directory) / "exit-live.json"
    if path.is_symlink() or not path.exists() or path.stat().st_mode & 0o077:
        raise ValueError("EXIT_CONTROLS_DISABLED")
    value = read_json(path, 16000)
    if (value.get("mode") != "OWNER_CLICK_LIMIT_SELL" or type(value.get("enabled")) is not bool
            or type(value.get("ai_data_sharing_enabled")) is not bool
            or not re.fullmatch(r"[a-f0-9]{64}", str(value.get("account_fingerprint", "")))):
        raise ValueError("EXIT_CONTROLS_INVALID")
    return value


def _valid_holding(item):
    try:
        symbol = item.get("symbol") if isinstance(item, dict) else None
        quantity = money(item.get("quantity"), zero=True) if isinstance(item, dict) else Decimal(0)
        currency = item.get("currency") if isinstance(item, dict) else None
        return bool(isinstance(symbol, str) and SYMBOL.fullmatch(symbol) and currency in ("KRW", "USD")
                    and quantity == quantity.to_integral_value() and 0 < quantity <= 20)
    except ValueError:
        return False


def _market_open(calendar, currency, now):
    country = "KR" if currency == "KRW" else "US"
    day = now.astimezone(KST if country == "KR" else NY).date().isoformat()
    today = calendar.get("today", {})
    if today.get("date") != day:
        return False
    regular = ((today.get("integrated") or {}).get("regularMarket") if country == "KR"
               else today.get("regularMarket")) or {}
    try:
        end = regular.get("singlePriceAuctionStartTime") or regular["endTime"]
        return instant(regular["startTime"]) <= now < instant(end)
    except (KeyError, TypeError, ValueError):
        return False


def _quote_price(row, now):
    if not isinstance(row, dict) or row.get("currency") not in ("KRW", "USD"):
        raise ValueError("EXIT_QUOTE_INVALID")
    if not 0 <= (now - instant(row["timestamp"])).total_seconds() <= 30:
        raise ValueError("EXIT_QUOTE_STALE")
    return money(row["lastPrice"])


def _limit(symbol, currency, price, quantity):
    return (validate_kr_limit(symbol, quantity, price)[2] if currency == "KRW"
            else validate_us_limit(symbol, quantity, price)[2])


def _latest_briefing(directory, symbol, currency):
    """Give the model dated research, never silently call it current."""
    directory = Path(directory)
    candidates = [directory / ("briefing.json" if currency == "KRW" else "us-briefing.json")]
    archive = directory.parent / "briefings" / ("morning" if currency == "KRW" else "us")
    for day in sorted(archive.glob("20??-??-??"), reverse=True)[:65]:
        root = day / "ready.json"
        candidates.extend([root] if root.is_file() else sorted(day.glob("*/ready.json"), reverse=True)[:1])
    for path in candidates:
        try:
            saved = read_json(path, 30_000_000)
            report = saved.get("report", saved)
            if not isinstance(report, dict):
                continue
            rows = report.get("all_rows", []) if currency == "KRW" else report.get("stocks", [])
            if not isinstance(rows, list):
                continue
            row = next((r for r in rows if r.get("code", r.get("symbol")) == symbol), None)
            if row:
                return {"date": report.get("as_of", report.get("date")), "archived": path != candidates[0],
                        "row": {key: row.get(key) for key in ("analysis", "action", "conclusion", "risk",
                               "invalidation", "next_check", "entry_plan", "plan", "grade") if key in row}}
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return None


class ExitBroker(ManualBroker):
    async def submit_sell(self, payload, *, currency, before_send):
        if (self.controls.get("enabled") is not True
                or self.controls.get("ai_data_sharing_enabled") is not True):
            raise DispatchRejected("EXIT_CONTROLS_DISABLED")
        symbol = payload.get("symbol")
        quantity = int(payload.get("quantity", "0"))
        limit = _limit(symbol, currency, payload.get("price"), quantity)
        expected = {"clientOrderId": payload.get("clientOrderId"), "symbol": symbol, "side": "SELL",
                    "orderType": "LIMIT", "timeInForce": "DAY", "quantity": str(quantity), "price": limit}
        if (payload != expected or not re.fullmatch(r"exit-[a-f0-9]{24}", str(expected["clientOrderId"]))):
            raise ValueError("EXIT_PAYLOAD_INVALID")
        response = await self._once("orders", expected, before_send=before_send)
        if response.get("clientOrderId") != expected["clientOrderId"]:
            raise OrderUncertain("ORDER_REFERENCE_MISMATCH")
        return response


class ExitReviews:
    def __init__(self, connection, directory, *, runtime=None, broker_factory=None,
                 analyzer=analyze_json, clock=lambda: datetime.now(KST)):
        self.connection = connection
        self.directory = Path(directory)
        self.path = self.directory / "exit-reviews.json"
        self.factory = broker_factory or (lambda controls: ExitBroker(controls, runtime=runtime))
        self.analyzer = analyzer
        self.clock = clock

    @contextmanager
    def ledger(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.directory / "exit-reviews.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            data = read_json(self.path, 5_000_000) if self.path.exists() else {"version": 1, "plans": {}, "reviews": {}}
            if data.get("version") != 1:
                raise ValueError("EXIT_LEDGER_INVALID")
            expected = deepcopy(data)

            def save():
                nonlocal expected
                current = read_json(self.path, 5_000_000) if self.path.exists() else {"version": 1, "plans": {}, "reviews": {}}
                if current != expected or self.path.is_symlink():
                    raise ValueError("EXIT_LEDGER_CHANGED")
                persist(self.path, data)
                expected = deepcopy(data)

            yield data, save

    async def prepare_plans(self):
        """One bounded daily research pass. No orders or Discord calls."""
        controls = load_controls(self.directory)
        if not controls["enabled"]:
            return
        if not controls["ai_data_sharing_enabled"]:
            raise ValueError("AI_DATA_SHARING_DISABLED")
        now = self.clock()
        day = now.astimezone(KST).date().isoformat()
        packets = []
        async with self.factory(controls) as broker:
            if account_fingerprint(broker.settings) != controls["account_fingerprint"]:
                raise ValueError("EXIT_ACCOUNT_CHANGED")
            raw = await broker.client.holdings()
            holdings = raw.get("items") if isinstance(raw, dict) else None
            if not isinstance(holdings, list):
                raise ValueError("EXIT_HOLDINGS_INVALID")
            eligible = [h for h in holdings if _valid_holding(h)]
            signature = hashlib.sha256(json.dumps(
                sorted((h["symbol"], h["currency"], str(h["quantity"]),
                        str(h.get("averagePurchasePrice"))) for h in eligible),
                separators=(",", ":")).encode()).hexdigest()
            with self.ledger() as (ledger, save):
                if (ledger.get("plan_day") == day and ledger.get("holdings_signature") == signature
                        and ledger.get("analysis_profile") == ANALYSIS_SETTINGS.profile
                        and all("average_purchase_price" in p for p in ledger.get("plans", {}).values())):
                    return
                if not eligible:
                    ledger.update(plan_day=day, holdings_signature=signature, plans={})
                    save()
                    return
            symbols = [h["symbol"] for h in eligible]
            quotes = await broker.client.get("prices", {"symbols": ",".join(symbols)})
            by_symbol = {q.get("symbol"): q for q in quotes if isinstance(q, dict)}
            for holding in eligible:
                symbol = holding["symbol"]
                quote = by_symbol.get(symbol)
                if not quote or quote.get("currency") != holding["currency"]:
                    continue
                try:
                    price = money(quote["lastPrice"])
                    candles = await broker.client.get("candles", {"symbol": symbol, "interval": "1d",
                                              "count": 40, "adjusted": "true"})
                    rows = candles.get("candles", [])
                    if not isinstance(rows, list) or len(rows) < 20:
                        continue
                    packets.append({"symbol": symbol, "name": safe_text(holding.get("name"), 80),
                        "currency": holding["currency"],
                        "average_purchase_price": str(holding.get("averagePurchasePrice")),
                        "quote_price": str(price), "quote_at": quote.get("timestamp"),
                        "daily_bars": [{k: r.get(k) for k in ("timestamp", "openPrice", "highPrice", "lowPrice", "closePrice", "volume")}
                                       for r in rows[:40]],
                        "dated_briefing": _latest_briefing(self.directory, symbol, holding["currency"])})
                except (KeyError, TypeError, ValueError):
                    continue
        if not packets:
            return
        prompt = ("보유주식의 조건부 매도 검토 가격을 종목별로 판단하라. 입력 JSON만 근거로 삼고 새로운 뉴스·실적·적정 기업가치를 지어내지 마라. "
                  "오래된 브리핑은 날짜를 명시하고 현재 사실로 단정하지 마라. 이 가격은 기업가치 적정가가 아니라 매도 여부를 다시 묻기 위한 가격이다. "
                  "SELL_REVIEW는 미래에 가격 조건이 충족되면 사용자에게 검토 메시지를 보낼 만한 경우를 뜻하며 즉시 매도 판단이 아니다. "
                  "최근 일봉의 고점·저점·종가와 매입단가로 설명 가능한 목표 도달 또는 하향 위험 이탈 가격이 있으면, "
                  "아직 그 가격에 도달하지 않았더라도 SELL_REVIEW를 선택하고 그 가격을 제시하라. "
                  "과거 브리핑이 오래됐다는 사실만으로 조건부 가격 제시를 포기하지 마라. "
                  "가격 근거가 부족하면 WATCH를 선택하라. "
                  "각 종목을 정확히 한 번 포함하라. trigger_price는 해당 통화의 실제 가격으로, KRW는 호가 단위, "
                  "USD는 $1 이상 0.01, 미만 0.0001 단위로 제시하라. direction은 목표 도달 또는 위험 가격 하향 이탈을 뜻한다. "
                  "reason과 basis에 사용한 수치·날짜 및 판단을 짧게 설명하라.\n"
                  + json.dumps({"as_of": now.isoformat(), "holdings": packets}, ensure_ascii=False))
        response = await self.analyzer(prompt, PLAN_SCHEMA, timeout=480)
        plans = response.get("plans") if isinstance(response, dict) else None
        by_packet = {p["symbol"]: p for p in packets}
        if not isinstance(plans, list) or len(plans) != len(packets) or {p.get("symbol") for p in plans} != set(by_packet):
            raise ValueError("EXIT_PLAN_MISMATCH")
        checked = {}
        for plan in plans:
            packet = by_packet[plan["symbol"]]
            holding = next(h for h in eligible if h["symbol"] == plan["symbol"])
            price = money(plan["trigger_price"])
            _limit(packet["symbol"], packet["currency"], price, int(money(holding["quantity"])))
            if not Decimal("0.5") <= price / money(packet["quote_price"]) <= Decimal("1.5"):
                raise ValueError("EXIT_PLAN_PRICE_OUTLIER")
            checked[plan["symbol"]] = {**plan, "currency": packet["currency"], "quantity": str(holding["quantity"]),
                                        "average_purchase_price": str(money(holding["averagePurchasePrice"])),
                                        "name": packet["name"], "created_at": now.isoformat(),
                                        "basis_date": day, "account_fingerprint": controls["account_fingerprint"]}
        with self.ledger() as (ledger, save):
            if load_controls(self.directory) != controls:
                raise ValueError("EXIT_CONTROLS_CHANGED")
            ledger["plans"] = checked
            ledger["plan_day"] = day
            ledger["holdings_signature"] = signature
            ledger["analysis_profile"] = ANALYSIS_SETTINGS.profile
            save()

    async def scan(self):
        """Open-market trigger scan; create one short-lived review per symbol/day."""
        controls = load_controls(self.directory)
        if not controls["enabled"] or not controls["ai_data_sharing_enabled"]:
            return
        now = self.clock()
        with self.ledger() as (ledger, _):
            plans = deepcopy(ledger.get("plans", {}))
            reviewed = {(r["symbol"], r["basis_date"]) for r in ledger["reviews"].values()}
        due = [p for p in plans.values() if p["decision"] == "SELL_REVIEW"
               and p["account_fingerprint"] == controls["account_fingerprint"]
               and (p["symbol"], p["basis_date"]) not in reviewed
               and now - instant(p["created_at"]) < timedelta(hours=24)]
        if not due:
            return
        async with self.factory(controls) as broker:
            holdings = await broker.client.holdings()
            held = {h.get("symbol"): h for h in holdings.get("items", []) if isinstance(h, dict)}
            prices = await broker.client.get("prices", {"symbols": ",".join(p["symbol"] for p in due)})
            quoted = {q.get("symbol"): q for q in prices if isinstance(q, dict)}
            calendars = {}
            for p in due:
                symbol, currency = p["symbol"], p["currency"]
                holding = held.get(symbol)
                if not holding or not _valid_holding(holding) or holding["currency"] != currency:
                    continue
                if int(money(holding["quantity"])) != int(money(p["quantity"])):
                    continue
                if money(holding["averagePurchasePrice"]) != money(p.get("average_purchase_price")):
                    continue
                try:
                    quote = quoted[symbol]
                    price = _quote_price(quote, self.clock())
                    trigger = money(p["trigger_price"])
                    reached = price >= trigger if p["direction"] == "AT_OR_ABOVE" else price <= trigger
                    if not reached:
                        continue
                    if currency not in calendars:
                        country = "KR" if currency == "KRW" else "US"
                        day = now.astimezone(KST if country == "KR" else NY).date().isoformat()
                        calendars[currency] = await broker.client.get("market-calendar/" + country, {"date": day})
                    if not _market_open(calendars[currency], currency, now):
                        continue
                    book = await broker.client.get("orderbook", {"symbol": symbol})
                    if not 0 <= (self.clock() - instant(book["timestamp"])).total_seconds() <= 30:
                        continue
                    bids = [money(b["price"]) for b in book.get("bids", []) if money(b.get("volume", 0), zero=True) > 0]
                    if not bids:
                        continue
                    bid = max(bids)
                    floor = trigger if p["direction"] == "AT_OR_ABOVE" else bid
                    if bid < floor:
                        continue
                    limit = _limit(symbol, currency, floor, int(money(p["quantity"])))
                except (KeyError, TypeError, ValueError):
                    continue
                with self.ledger() as (ledger, save):
                    if any(r["symbol"] == symbol and r["basis_date"] == p["basis_date"] for r in ledger["reviews"].values()):
                        continue
                    review_id = uuid.uuid4().hex[:16]
                    ledger["reviews"][review_id] = {"id": review_id, "symbol": symbol, "name": p["name"],
                        "currency": currency, "quantity": int(money(p["quantity"])), "limit": limit,
                        "average_purchase_price": p["average_purchase_price"],
                        "trigger_price": str(trigger), "direction": p["direction"], "reason": p["reason"],
                        "basis": p["basis"], "basis_date": p["basis_date"],
                        "account_fingerprint": controls["account_fingerprint"],
                        "client_id": "exit-" + uuid.uuid4().hex[:24], "status": "READY",
                        "created_at": now.isoformat(), "expires_at": (now + timedelta(minutes=10)).isoformat()}
                    save()

    def pending(self):
        with self.ledger() as (ledger, _):
            return [deepcopy(r) for r in ledger["reviews"].values() if r["status"] == "READY"]

    def sent(self):
        with self.ledger() as (ledger, _):
            return [deepcopy(r) for r in ledger["reviews"].values() if r["status"] == "SENT"
                    and r.get("message_id") and r.get("channel_id")]

    def mark_sent(self, review_id, message_id, channel_id):
        with self.ledger() as (ledger, save):
            row = ledger["reviews"].get(review_id)
            if not row or row["status"] != "SENDING":
                raise ValueError("EXIT_DELIVERY_CHANGED")
            row.update(status="SENT", message_id=str(message_id), channel_id=str(channel_id))
            save()

    def mark_sending(self, review_id):
        with self.ledger() as (ledger, save):
            row = ledger["reviews"].get(review_id)
            if not row or row["status"] != "READY":
                return False
            row["status"] = "SENDING"
            save()
            return True

    def decline(self, review_id, interaction):
        with self.ledger() as (ledger, save):
            row = ledger["reviews"].get(review_id)
            self._authorize(row, interaction)
            if row["status"] == "SENT":
                row.update(status="DECLINED", decision_interaction=str(interaction.id))
                save()
            return deepcopy(row)

    def _authorize(self, row, interaction):
        if (not row or not REVIEW_ID.fullmatch(row.get("id", ""))
                or str(interaction.user.id) != self.connection["owner_user_id"]
                or str(interaction.application_id) != self.connection["application_id"]
                or str(interaction.message.id) != row.get("message_id")
                or str(interaction.channel_id) != row.get("channel_id")):
            raise ValueError("EXIT_UNAUTHORIZED")

    async def sell(self, review_id, interaction):
        """One click, one durable intent, one broker POST at most."""
        controls = load_controls(self.directory)
        now = self.clock()
        with self.ledger() as (ledger, save):
            row = ledger["reviews"].get(review_id)
            self._authorize(row, interaction)
            if row["status"] != "SENT":
                return deepcopy(row)
            if (not controls["enabled"] or not controls["ai_data_sharing_enabled"]
                    or row["account_fingerprint"] != controls["account_fingerprint"]):
                raise ValueError("EXIT_CONTROLS_CHANGED")
            if now >= instant(row["expires_at"]):
                row["status"] = "EXPIRED"
                save()
                return deepcopy(row)
            if any(r["status"] in {"SUBMITTING", "UNKNOWN", "ACCEPTED"}
                   and r["symbol"] == row["symbol"] for r in ledger["reviews"].values()):
                raise ValueError("EXIT_ORDER_ALREADY_PENDING")
            async with self.factory(controls) as broker:
                if account_fingerprint(broker.settings) != row["account_fingerprint"]:
                    raise ValueError("EXIT_ACCOUNT_CHANGED")
                holdings = await broker.client.holdings()
                held = next((h for h in holdings.get("items", []) if h.get("symbol") == row["symbol"]), None)
                if not held or not _valid_holding(held) or held["currency"] != row["currency"]:
                    raise ValueError("EXIT_HOLDING_CHANGED")
                if int(money(held["quantity"])) != row["quantity"]:
                    raise ValueError("EXIT_HOLDING_CHANGED")
                if money(held["averagePurchasePrice"]) != money(row["average_purchase_price"]):
                    raise ValueError("EXIT_HOLDING_CHANGED")
                sellable = await broker.client.get("sellable-quantity", {"symbol": row["symbol"]}, account=True)
                if money(sellable["sellableQuantity"], zero=True) < row["quantity"]:
                    raise ValueError("EXIT_NOT_SELLABLE")
                prices = await broker.client.get("prices", {"symbols": row["symbol"]})
                if len(prices) != 1 or prices[0].get("symbol") != row["symbol"]:
                    raise ValueError("EXIT_QUOTE_INVALID")
                _quote_price(prices[0], self.clock())
                country = "KR" if row["currency"] == "KRW" else "US"
                day = now.astimezone(KST if country == "KR" else NY).date().isoformat()
                calendar = await broker.client.get("market-calendar/" + country, {"date": day})
                if not _market_open(calendar, row["currency"], self.clock()):
                    raise ValueError("EXIT_MARKET_CLOSED")
                book = await broker.client.get("orderbook", {"symbol": row["symbol"]})
                if not 0 <= (self.clock() - instant(book["timestamp"])).total_seconds() <= 30:
                    raise ValueError("EXIT_BOOK_STALE")
                bids = [money(b["price"]) for b in book.get("bids", []) if money(b.get("volume", 0), zero=True) > 0]
                if not bids or max(bids) < money(row["limit"]):
                    raise ValueError("EXIT_PRICE_BELOW_LIMIT")
                open_orders = await broker.client.get("orders", {"status": "OPEN", "symbol": row["symbol"], "limit": 100}, account=True)
                if (not isinstance(open_orders, dict) or not isinstance(open_orders.get("orders"), list)
                        or type(open_orders.get("hasNext")) is not bool):
                    raise ValueError("EXIT_ORDERS_INVALID")
                if open_orders.get("orders") or open_orders.get("hasNext"):
                    raise ValueError("EXIT_OTHER_ORDER_OPEN")
                payload = {"clientOrderId": row["client_id"], "symbol": row["symbol"], "side": "SELL",
                           "orderType": "LIMIT", "timeInForce": "DAY", "quantity": str(row["quantity"]),
                           "price": row["limit"]}
                row.update(status="SUBMITTING", submitted_at=self.clock().isoformat(),
                           decision_interaction=str(interaction.id))
                save()
                expected = deepcopy(ledger)

                def before_send():
                    try:
                        return (load_controls(self.directory) == controls
                                and read_json(self.path, 5_000_000) == expected
                                and self.clock() < instant(row["expires_at"])
                                and account_fingerprint(broker.settings) == row["account_fingerprint"])
                    except Exception:
                        return False

                try:
                    answer = await broker.submit_sell(payload, currency=row["currency"], before_send=before_send)
                    broker_id = order_id(answer["orderId"])
                except DispatchRejected:
                    row["status"] = "BLOCKED"
                    save()
                except OrderRejected:
                    row["status"] = "REJECTED"
                    save()
                except BaseException:
                    row["status"] = "UNKNOWN"
                    save()
                    raise
                else:
                    row.update(status="ACCEPTED", broker_id=broker_id)
                    save()
            return deepcopy(row)


def review_text(row):
    unit = "원" if row["currency"] == "KRW" else "달러"
    price = f"{money(row['limit']):,}"
    return (f"**매도 검토 · {safe_text(row['name'], 60)} ({row['symbol']})**\n"
            f"보유 {row['quantity']}주 전량 · **최저 지정가 {price}{unit}** · 당일 주문\n"
            f"판단: {safe_text(row['reason'], 300)}\n"
            f"근거: {safe_text(row['basis'], 300)} (분석일 {row['basis_date']})\n"
            f"**{instant(row['expires_at']).astimezone(KST).strftime('%H:%M')}까지 ‘팔기’를 누르면 실제 계좌에 매도 주문을 한 번 접수합니다.** "
            "그때 보유·매도가능수량·시세·호가·장 시간을 다시 확인합니다. 접수와 체결은 다르며 지정가에 체결되지 않을 수 있습니다.")
