"""No network, Discord delivery, or real brokerage order in these checks."""

import hashlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from backend.app.discord_commands import write_private_json
from backend.app.exit_reviews import ExitReviews, _limit, _market_open, review_text

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=KST)
ACCOUNT = "test-account"
FINGERPRINT = hashlib.sha256(ACCOUNT.encode()).hexdigest()


class FakeClient:
    def __init__(self):
        self.quantity = "2"
        self.average = "34500"
        self.bid = "35000"
        self.open_orders = []
        self.malformed_orders = False

    async def holdings(self):
        return {"items": [{"symbol": "439260", "name": "대한조선", "currency": "KRW",
                            "quantity": self.quantity, "averagePurchasePrice": self.average}]}

    async def get(self, path, params=None, account=False):
        if path == "sellable-quantity":
            return {"sellableQuantity": self.quantity}
        if path == "prices":
            return [{"symbol": "439260", "currency": "KRW", "lastPrice": "35700",
                     "timestamp": NOW.isoformat()}]
        if path == "market-calendar/KR":
            return {"today": {"date": "2026-11-23", "integrated": {"regularMarket": {
                "startTime": "2026-11-23T09:00:00+09:00", "endTime": "2026-11-23T15:30:00+09:00"}}}}
        if path == "orderbook":
            return {"timestamp": NOW.isoformat(), "bids": [{"price": self.bid, "volume": "2"}]}
        if path == "candles":
            return {"candles": [{"timestamp": f"2026-10-{day:02d}", "openPrice": "34000",
                                 "highPrice": "36000", "lowPrice": "33000", "closePrice": "35000",
                                 "volume": "1000"} for day in range(1, 21)]}
        if path == "orders":
            if self.malformed_orders:
                return {"orders": []}
            return {"orders": self.open_orders, "hasNext": False}
        raise AssertionError(path)


class FakeBroker:
    def __init__(self, client):
        self.settings = SimpleNamespace(toss_account_seq=ACCOUNT)
        self.client = client
        self.posts = []
        self.uncertain = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def submit_sell(self, payload, *, currency, before_send):
        assert currency == "KRW"
        assert before_send() is True
        self.posts.append(payload)
        if self.uncertain:
            raise RuntimeError("response lost after POST")
        return {"orderId": "fake-sell-1", "clientOrderId": payload["clientOrderId"]}


def setup(tmp_path):
    config = {"owner_user_id": "12345678901234567", "application_id": "100000000000000001"}
    controls = {"mode": "OWNER_CLICK_LIMIT_SELL", "enabled": True, "ai_data_sharing_enabled": True,
                "account_fingerprint": FINGERPRINT}
    write_private_json(tmp_path / "exit-live.json", controls)
    client = FakeClient()
    broker = FakeBroker(client)
    service = ExitReviews(config, tmp_path, broker_factory=lambda _: broker, clock=lambda: NOW)
    review_id = "a" * 16
    with service.ledger() as (ledger, save):
        ledger["reviews"][review_id] = {"id": review_id, "symbol": "439260", "name": "대한조선",
            "currency": "KRW", "quantity": 2, "average_purchase_price": "34500", "limit": "35000", "trigger_price": "35000",
            "direction": "AT_OR_ABOVE", "reason": "시험 이유", "basis": "시험 근거",
            "basis_date": "2026-11-23", "account_fingerprint": FINGERPRINT,
            "client_id": "exit-" + "b" * 24, "status": "SENT",
            "created_at": NOW.isoformat(), "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
            "message_id": "10", "channel_id": "11"}
        save()
    interaction = SimpleNamespace(id=12, application_id=int(config["application_id"]),
        user=SimpleNamespace(id=int(config["owner_user_id"])),
        message=SimpleNamespace(id=10), channel_id=11)
    return service, broker, interaction, review_id


@pytest.mark.asyncio
async def test_owner_click_sends_one_limit_sell_and_repeat_does_not_resend(tmp_path):
    service, broker, interaction, review_id = setup(tmp_path)
    row = await service.sell(review_id, interaction)
    assert row["status"] == "ACCEPTED"
    assert broker.posts == [{"clientOrderId": "exit-" + "b" * 24, "symbol": "439260",
                             "side": "SELL", "orderType": "LIMIT", "timeInForce": "DAY",
                             "quantity": "2", "price": "35000"}]
    assert (await service.sell(review_id, interaction))["status"] == "ACCEPTED"
    assert len(broker.posts) == 1


@pytest.mark.asyncio
async def test_changed_holding_and_lower_bid_block_before_post(tmp_path):
    service, broker, interaction, review_id = setup(tmp_path)
    broker.client.quantity = "1"
    with pytest.raises(ValueError, match="EXIT_HOLDING_CHANGED"):
        await service.sell(review_id, interaction)
    assert not broker.posts
    broker.client.quantity = "2"
    broker.client.average = "35000"
    with pytest.raises(ValueError, match="EXIT_HOLDING_CHANGED"):
        await service.sell(review_id, interaction)
    assert not broker.posts
    broker.client.average = "34500"
    broker.client.bid = "34900"
    with pytest.raises(ValueError, match="EXIT_PRICE_BELOW_LIMIT"):
        await service.sell(review_id, interaction)
    assert not broker.posts


@pytest.mark.asyncio
async def test_uncertain_response_is_durable_and_never_retried(tmp_path):
    service, broker, interaction, review_id = setup(tmp_path)
    broker.uncertain = True
    with pytest.raises(RuntimeError):
        await service.sell(review_id, interaction)
    assert json.loads(service.path.read_text())["reviews"][review_id]["status"] == "UNKNOWN"
    assert (await service.sell(review_id, interaction))["status"] == "UNKNOWN"
    assert len(broker.posts) == 1


@pytest.mark.asyncio
async def test_other_open_order_blocks_and_wrong_message_denied(tmp_path):
    service, broker, interaction, review_id = setup(tmp_path)
    broker.client.open_orders = [{"orderId": "outside-order"}]
    with pytest.raises(ValueError, match="EXIT_OTHER_ORDER_OPEN"):
        await service.sell(review_id, interaction)
    assert not broker.posts
    interaction.message.id = 999
    with pytest.raises(ValueError, match="EXIT_UNAUTHORIZED"):
        await service.sell(review_id, interaction)


@pytest.mark.asyncio
async def test_incomplete_open_order_response_blocks_sell(tmp_path):
    service, broker, interaction, review_id = setup(tmp_path)
    broker.client.malformed_orders = True
    with pytest.raises(ValueError, match="EXIT_ORDERS_INVALID"):
        await service.sell(review_id, interaction)
    assert not broker.posts


@pytest.mark.asyncio
async def test_ai_data_approval_revoked_blocks_analysis_and_sell(tmp_path):
    service, broker, interaction, review_id = setup(tmp_path)
    controls = json.loads((tmp_path / "exit-live.json").read_text())
    controls["ai_data_sharing_enabled"] = False
    write_private_json(tmp_path / "exit-live.json", controls)
    with pytest.raises(ValueError, match="AI_DATA_SHARING_DISABLED"):
        await service.prepare_plans()
    assert await service.scan() is None
    with pytest.raises(ValueError, match="EXIT_CONTROLS_CHANGED"):
        await service.sell(review_id, interaction)
    assert not broker.posts


def test_price_market_and_review_copy(tmp_path):
    service, _, _, review_id = setup(tmp_path)
    assert _limit("439260", "KRW", "35000", 2) == "35000"
    assert _market_open({"today": {"date": "2026-11-23", "integrated": {"regularMarket": {
        "startTime": "2026-11-23T09:00:00+09:00", "endTime": "2026-11-23T15:30:00+09:00"}}}},
        "KRW", NOW)
    assert "실제 계좌" in review_text(service.sent()[0])
    assert service.sent()[0]["id"] == review_id


@pytest.mark.asyncio
async def test_daily_research_scans_holding_and_creates_one_owner_review(tmp_path):
    config = {"owner_user_id": "12345678901234567", "application_id": "100000000000000001"}
    write_private_json(tmp_path / "exit-live.json", {"mode": "OWNER_CLICK_LIMIT_SELL", "enabled": True,
                                                     "ai_data_sharing_enabled": True,
                                                     "account_fingerprint": FINGERPRINT})
    client = FakeClient()
    broker = FakeBroker(client)
    calls = []

    async def analyze(prompt, schema, *, timeout):
        calls.append(prompt)
        assert schema["properties"]["plans"]["type"] == "array"
        assert timeout == 480
        return {"plans": [{"symbol": "439260", "decision": "SELL_REVIEW", "direction": "AT_OR_ABOVE",
                           "trigger_price": 35000, "reason": "저항 구간 도달", "basis": "최근 일봉 20개"}]}

    service = ExitReviews(config, tmp_path, broker_factory=lambda _: broker,
                          analyzer=analyze, clock=lambda: NOW)
    await service.prepare_plans()
    await service.prepare_plans()
    assert len(calls) == 1
    await service.scan()
    assert len(service.pending()) == 1
    await service.scan()
    row = service.pending()[0]
    assert service.mark_sending(row["id"])
    service.mark_sent(row["id"], 100, 200)
    assert service.sent()[0]["status"] == "SENT"
    assert not broker.posts
