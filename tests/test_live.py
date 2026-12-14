"""All financial writes use mocks. Never connect to a real brokerage in tests."""

import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.domain import Bar, iso
from backend.app.engine import TradingEngine
from backend.app.entry_history import evaluate_entry_history
from backend.app.live import LiveEngine, LiveLimits, create_review, live_public
from backend.app.live_broker import TossExecution, WriteRejected
from backend.app.main import create_app
from backend.app.toss import BrokerError, TossClient

NOW = datetime(2026, 9, 22, 14, 0, 10, tzinfo=timezone.utc)
HEADERS = {"origin": "http://127.0.0.1:3000", "x-terminal-client": "local"}


def remote(order, filled=0, price=50, status="PENDING", commission=0, tax=0):
    return {
        "orderId": order["broker_order_id"],
        "symbol": "SOXL",
        "side": order["side"],
        "orderType": "LIMIT",
        "timeInForce": "DAY",
        "currency": "USD",
        "quantity": str(order["quantity"]),
        "price": str(order["limit_price"]),
        "status": status,
        "execution": {
            "filledQuantity": str(filled),
            "filledAmount": str(filled * price),
            "averageFilledPrice": str(price) if filled else None,
            "commission": commission,
            "tax": tax,
            "filledAt": iso(NOW) if filled else None,
        },
    }


class FakeBroker:
    def __init__(self):
        self.quantity = 0
        self.cash = 1000
        self.open_orders = []
        self.remote = {}
        self.account_no = "00001234"
        self.reads = 0

    async def accounts(self):
        return [{"accountSeq": 3, "accountNo": self.account_no, "accountType": "BROKERAGE"}]

    async def holdings(self):
        self.reads += 1
        return {"items": [{"symbol": "SOXL", "quantity": str(self.quantity)}]}

    async def buying_power(self):
        return {"currency": "USD", "cashBuyingPower": str(self.cash)}

    async def orders(self, status):
        assert status == "OPEN"
        return self.open_orders

    async def commissions(self):
        return [{"marketCountry": "US", "commissionRate": "0.001", "startDate": None, "endDate": None}]

    async def order(self, key):
        return copy.deepcopy(self.remote[key])

    async def get(self, path, params, account):
        assert (path, params, account) == ("sellable-quantity", {"symbol": "SOXL"}, True)
        return {"sellableQuantity": str(self.quantity)}


class FakeExecution:
    def __init__(self, engine, broker):
        self.engine, self.broker = engine, broker
        self.submits, self.cancels = [], []
        self.error = None

    async def submit(self, order):
        assert self.engine.db.records("live_orders")  # Intent durable before dispatch.
        if not self.engine.write_gate(order, "submit"):
            raise WriteRejected("LIVE_NOT_AUTHORIZED")
        self.submits.append(copy.deepcopy(order))
        if self.error:
            raise self.error
        key = f"broker-{len(self.submits)}"
        self.broker.remote[key] = remote({**order, "broker_order_id": key})
        return {"orderId": key}

    async def cancel(self, order):
        assert self.engine.write_gate(order, "cancel")
        self.cancels.append(order["broker_order_id"])
        if self.error:
            raise self.error
        key = "cancel-" + order["broker_order_id"]
        self.broker.remote[key] = {"status": "PENDING_CANCEL"}
        return {"orderId": key}


@pytest.fixture
def rig(store, monkeypatch):
    monkeypatch.setattr("backend.app.live.utcnow", lambda: NOW)
    config = Settings(_env_file=None, toss_account_seq="3", data_source="toss")
    market = {
        "source": "toss",
        "kill_level": 0,
        "ws_status": "CONNECTED",
        "reconciled": True,
        "quotes": {"SOXL": {"bid": 50.0, "ask": 50.01, "time": iso(NOW), "quote_time": iso(NOW)}},
    }
    broker = FakeBroker()
    market["broker_account"] = {
        "calendar": {
            "today": {
                "date": "2026-09-22",
                "regularMarket": {"startTime": "2026-09-22T13:30:00Z", "endTime": "2026-09-22T20:00:00Z"},
            }
        }
    }
    history = {
        symbol: [Bar(symbol, iso(NOW - timedelta(minutes=30 - minute, seconds=10)),
                     50, 50, 50, 50, 1000, "toss_rest") for minute in range(1, 31)]
        for symbol in config.symbols
    }
    market["entry_history"] = evaluate_entry_history(
        history, symbols=config.symbols, now=NOW, stale_seconds=config.stale_seconds,
    )
    engine = LiveEngine(config, store, broker, market, history)
    engine.executor = FakeExecution(engine, broker)
    signal = SimpleNamespace(signal="BUY", reason=["test"], dict=lambda: {"signal": "BUY"})
    monkeypatch.setitem(
        __import__("backend.app.live", fromlist=["STRATEGIES"]).STRATEGIES,
        "multifactor",
        SimpleNamespace(generate_signal=lambda *_: signal),
    )
    return engine, broker


async def approve(engine, **changes):
    await engine.synchronize()
    limits = LiveLimits(budget_usd=1000, max_order_usd=100, max_daily_loss_usd=10, **changes)
    review = create_review(engine.db, limits, engine.c)
    payload = {
        "token": review["token"],
        "account_last4": "1234",
        "confirmation": "실제 돈으로 거래합니다",
        "acknowledge_risk": True,
    }
    await engine.arm(payload)
    return payload


def incomplete_entry_history(engine):
    del engine.history["SOXL"][0]
    engine.market["entry_history"] = evaluate_entry_history(
        engine.history, symbols=engine.c.symbols, now=NOW, stale_seconds=engine.c.stale_seconds,
    )
    assert engine.market["entry_history"]["block"] == "ENTRY_HISTORY_INCOMPLETE"


async def test_missing_history_prefix_prevents_flat_live_arming(rig):
    engine, _ = rig
    incomplete_entry_history(engine)
    with pytest.raises(ValueError, match="ENTRY_HISTORY_INCOMPLETE"):
        await approve(engine)
    assert not engine.s["armed"] and not engine.executor.submits


async def test_history_gap_at_dispatch_cannot_send_live_buy(rig):
    engine, _ = rig
    await approve(engine)
    incomplete_entry_history(engine)
    order = await engine.submit("BUY", 1, 50, ["test"])
    assert order["status"] == "REJECTED"
    assert not engine.executor.submits


async def test_history_gap_cancels_pending_live_buy(rig):
    engine, _ = rig
    await approve(engine)
    order = await engine.submit("BUY", 1, 50, ["test"])
    incomplete_entry_history(engine)
    engine.next_sync = float("inf")
    await engine.step()
    assert engine.executor.cancels == [order["broker_order_id"]]
    assert len(engine.executor.submits) == 1


async def test_history_gap_preserves_pending_live_sell_and_owned_position_rearming(rig):
    engine, broker = rig
    await approve(engine)
    buy = await engine.submit("BUY", 1, 50, ["test"])
    broker.remote[buy["broker_order_id"]] = remote(buy, 1, 50, "FILLED", 0, 0)
    broker.quantity = 1
    await engine.synchronize()
    engine.request_stop()
    incomplete_entry_history(engine)
    await approve(engine)  # Explicit review may restore protective exits for an owned position.
    sell = await engine.submit("SELL", 1, 49, ["STOP_LOSS_ON_CLOSE"])
    assert sell["status"] == "SUBMITTED"
    engine.next_sync = float("inf")
    await engine.step()
    assert not engine.executor.cancels
    assert engine.executor.submits[-1]["side"] == "SELL"


async def test_history_gap_still_allows_fresh_stop_loss_exit(rig):
    engine, broker = rig
    await approve(engine)
    buy = await engine.submit("BUY", 1, 50, ["test"])
    broker.remote[buy["broker_order_id"]] = remote(buy, 1, 50, "FILLED", 0, 0)
    broker.quantity = 1
    await engine.synchronize()
    incomplete_entry_history(engine)
    engine.market["quotes"]["SOXL"].update(bid=49, ask=49.01)
    old = engine.history["SOXL"][-1]
    engine.history["SOXL"][-1] = Bar("SOXL", old.time, 49, 49, 49, 49, 1000, "toss_rest")
    await engine.decide()
    assert engine.executor.submits[-1]["side"] == "SELL"
    assert engine.executor.submits[-1]["reason"] == ["STOP_LOSS_ON_CLOSE"]


async def test_default_disarmed_restart_and_review_single_use(rig):
    e, b = rig
    await e.step()
    assert not e.s["armed"] and not e.executor.submits
    payload = await approve(e)
    assert e.s["armed"]
    e.request_stop()
    with pytest.raises(ValueError, match="REVIEW_EXPIRED"):
        await e.arm(payload)
    await approve(e)
    restarted = LiveEngine(e.c, e.db, b, e.market, e.history)
    assert not restarted.s["armed"] and restarted.s["paused"]
    with pytest.raises(ValueError, match="REVIEW_EXPIRED"):
        await restarted.arm(payload)


@pytest.mark.parametrize(
    "change,code",
    [
        ({"account_last4": "9999"}, "ACCOUNT_CONFIRMATION"),
        ({"confirmation": "yes"}, "CONFIRMATION_REQUIRED"),
        ({"acknowledge_risk": False}, "CONFIRMATION_REQUIRED"),
    ],
)
async def test_invalid_confirmation_never_arms(rig, change, code):
    e, _ = rig
    await e.synchronize()
    r = create_review(e.db, LiveLimits(budget_usd=500, max_order_usd=100, max_daily_loss_usd=5), e.c)
    p = {
        "token": r["token"],
        "account_last4": "1234",
        "confirmation": "실제 돈으로 거래합니다",
        "acknowledge_risk": True,
        **change,
    }
    with pytest.raises(ValueError, match=code):
        await e.arm(p)
    assert not e.s["armed"] and not e.executor.submits
    with pytest.raises(ValueError, match="REVIEW_EXPIRED"):
        await e.arm(p)


async def test_review_expiry_config_and_account_binding(rig, monkeypatch):
    e, b = rig
    await e.synchronize()
    limits = LiveLimits(budget_usd=500, max_order_usd=100, max_daily_loss_usd=5)
    r = create_review(e.db, limits, e.c)
    p = {
        "token": r["token"],
        "account_last4": "1234",
        "confirmation": "실제 돈으로 거래합니다",
        "acknowledge_risk": True,
    }
    monkeypatch.setattr("backend.app.live.utcnow", lambda: NOW + timedelta(seconds=121))
    with pytest.raises(ValueError, match="REVIEW_EXPIRED"):
        await e.arm(p)
    monkeypatch.setattr("backend.app.live.utcnow", lambda: NOW)
    r = create_review(e.db, limits, e.c)
    e.c.stop_loss_pct = 0.01
    with pytest.raises(ValueError, match="REVIEW_CHANGED"):
        await e.arm({**p, "token": r["token"]})
    b.account_no = "99991234"  # Same seq and suffix still cannot switch the account.
    restarted = LiveEngine(e.c, e.db, b, e.market, e.history)
    with pytest.raises(ValueError, match="ACCOUNT_CHANGED"):
        await restarted.synchronize()
    assert not restarted.s["account_verified"]


async def test_global_stop_during_arm_cannot_be_overwritten(rig):
    e, b = rig
    await e.synchronize()
    original = b.holdings

    async def interrupt():
        e.request_stop()
        return await original()

    b.holdings = interrupt
    with pytest.raises(ValueError, match="REVIEW_INTERRUPTED"):
        await approve(e)
    assert not e.s["armed"]


@pytest.mark.parametrize(
    "case,code",
    [
        ("holdings", "HOLDINGS_MISMATCH"),
        ("external", "EXTERNAL_SOXL_ORDER"),
        ("funds", "INSUFFICIENT_USD"),
        ("closed", "MARKET_CLOSED"),
        ("stale", "STALE_ORDERBOOK"),
    ],
)
async def test_arming_blocks_unverified_conditions(rig, monkeypatch, case, code):
    e, b = rig
    if case == "holdings":
        b.quantity = 1
    if case == "external":
        b.open_orders = [{"symbol": "SOXL", "orderId": "external"}]
    if case == "funds":
        b.cash = 999
    if case == "closed":
        monkeypatch.setattr("backend.app.live.market_for_state", lambda *_: {"open": False})
    if case == "stale":
        e.market["quotes"]["SOXL"]["quote_time"] = iso(NOW - timedelta(seconds=31))
    with pytest.raises(ValueError, match=code):
        await approve(e)
    assert not e.s["armed"] and not e.executor.submits and not e.executor.cancels


async def test_one_order_per_bar_integer_cash_limits_and_pending(rig):
    e, b = rig
    await approve(e)
    await e.decide()
    await e.decide()
    assert len(e.executor.submits) == 1
    order = e.s["orders"][0]
    assert order["quantity"] == 1 and order["limit_price"] == 50.03
    assert order["quantity"] * order["limit_price"] * 1.001 <= 100
    with pytest.raises(ValueError, match="PENDING_OR_UNKNOWN_ORDER"):
        await e.submit("BUY", 1, 50.03, ["duplicate"])
    assert not e.s["quantity"]  # Broker acknowledgement is not a fill.


async def test_insufficient_one_share_and_last_moment_stop(rig):
    e, b = rig
    await approve(e)
    b.cash = 20
    await e.decide()
    assert not e.executor.submits and e.s["block"] == "LIVE_BELOW_ONE_SHARE"
    e.db.enqueue("urgent", {"action": "live_cancel"})
    order = await e.submit("BUY", 1, 50, ["test"])
    assert order["status"] == "REJECTED" and not e.executor.submits


async def test_unknown_is_durable_never_retried_across_ttl_or_restart(rig, monkeypatch):
    e, b = rig
    await approve(e)
    e.executor.error = httpx.ReadTimeout("mock")
    order = await e.submit("BUY", 1, 50, ["test"])
    assert order["status"] == "UNKNOWN" and not e.s["armed"]
    restarted = LiveEngine(e.c, e.db, b, e.market, e.history)
    restarted.executor = FakeExecution(restarted, b)
    monkeypatch.setattr("backend.app.live.utcnow", lambda: NOW + timedelta(minutes=15))
    await restarted.step()
    assert restarted.s["last_error"] == "LIVE_ORDER_UNKNOWN"
    assert not restarted.executor.submits and not restarted.executor.cancels
    assert len(e.executor.submits) == 1


async def test_crash_before_order_id_is_unknown(rig):
    e, b = rig
    await approve(e)
    order = await e.submit("BUY", 1, 50, ["test"])
    order.update(status="SUBMITTING", broker_order_id=None)
    e.save()
    restarted = LiveEngine(e.c, e.db, b, e.market, e.history)
    assert restarted.s["orders"][0]["status"] == "UNKNOWN"
    assert not restarted.s["armed"]


async def test_partial_fill_cancel_new_id_and_deterministic_fee_ledger(rig):
    e, b = rig
    await approve(e)
    order = await e.submit("BUY", 1, 50, ["test"])
    # Replay a historical two-share order to exercise cumulative partial execution.
    order["quantity"] = 2
    b.remote[order["broker_order_id"]] = remote(order, 1, 50, "PARTIAL_FILLED", None, None)
    b.quantity = 1
    await e.synchronize()
    assert e.s["quantity"] == 1 and e.s["fees_pending"]
    await e.cancel(order)
    assert order["cancel_order_id"] != order["broker_order_id"] and order["status"] == "CANCEL_PENDING"
    assert e.s["quantity"] == 1
    b.remote[order["broker_order_id"]] = remote(order, 1, 50, "CANCELED", "0.05", "0")
    b.remote[order["cancel_order_id"]] = {"status": "CANCELED"}
    await e.synchronize()
    expected = (e.s["quantity"], e.s["basis"], e.s["fees"], e.s["realized"])
    await e.synchronize()
    assert expected == (e.s["quantity"], e.s["basis"], e.s["fees"], e.s["realized"])
    assert order["status"] == "CANCELLED" and not e.s["fees_pending"] and len(e.executor.cancels) == 1
    # Actual sell receipt closes only the owned position; cancellation fills never counted twice.
    sell = await e.submit("SELL", 1, 49, ["test"])
    b.remote[sell["broker_order_id"]] = remote(sell, 1, 49, "FILLED", "0.05", "0.01")
    b.quantity = 0
    await e.synchronize()
    assert e.s["quantity"] == 0 and e.s["basis"] == 0
    assert e.s["realized"] == pytest.approx(-1.11) and e.s["fees"] == pytest.approx(0.11)
    assert e.s["loss_streak"] == 1
    restarted = LiveEngine(e.c, e.db, b, e.market, e.history)
    await restarted.synchronize()
    assert restarted.s["realized"] == pytest.approx(-1.11) and not restarted.s["armed"]


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("mock"), WriteRejected("ORDER_HTTP_400")])
async def test_cancel_unknown_or_rejected_keeps_original_and_no_retry(rig, failure):
    e, b = rig
    await approve(e)
    o = await e.submit("BUY", 1, 50, ["test"])
    e.executor.error = failure
    await e.cancel(o)
    await e.cancel(o)
    assert len(e.executor.cancels) == 1 and not e.s["armed"]
    assert o["status"] == "CANCEL_PENDING" and o["broker_order_id"]
    await e.synchronize()
    assert o["status"] == "SUBMITTED"  # Original remains open.
    await e.cancel(o)
    assert len(e.executor.cancels) == 1


async def test_cancel_rejected_operation_never_replaces_original(rig):
    e, b = rig
    await approve(e)
    o = await e.submit("BUY", 1, 50, ["test"])
    await e.cancel(o)
    b.remote[o["cancel_order_id"]] = {"status": "CANCEL_REJECTED"}
    await e.synchronize()
    assert not e.s["armed"] and o["status"] == "SUBMITTED" and o["cancel_error"] == "LIVE_CANCEL_REJECTED"


@pytest.mark.parametrize(
    "change",
    [
        {"symbol": "QQQ"},
        {"side": "SELL"},
        {"quantity": "2"},
        {"price": "51"},
        {"currency": "KRW"},
        {"orderType": "MARKET"},
    ],
)
async def test_broker_identity_mismatch_rejected(rig, change):
    e, b = rig
    await approve(e)
    o = await e.submit("BUY", 1, 50, ["test"])
    with pytest.raises(ValueError, match="IDENTITY_MISMATCH"):
        e.apply_remote(o, {**remote(o), **change})


async def test_fill_regression_overfill_limit_violation(rig):
    e, b = rig
    await approve(e)
    o = await e.submit("BUY", 1, 50, ["test"])
    with pytest.raises(ValueError, match="REGRESSION"):
        e.apply_remote(o, remote(o, 2, 50, "FILLED"))
    with pytest.raises(ValueError, match="LIMIT_VIOLATION"):
        e.apply_remote(o, remote(o, 1, 51, "FILLED"))
    e.apply_remote(o, remote(o, 1, 50, "FILLED"))
    with pytest.raises(ValueError, match="REGRESSION"):
        e.apply_remote(o, remote(o, 0))


async def test_daily_loss_persists_and_rearming_does_not_reset(rig):
    e, b = rig
    await approve(e)
    o = await e.submit("BUY", 1, 50, ["test"])
    b.remote[o["broker_order_id"]] = remote(o, 1, 50, "FILLED", 0, 0)
    b.quantity = 1
    await e.synchronize()
    e.market["quotes"]["SOXL"].update(bid=39, ask=39.01)
    e.recompute()
    assert e.s["daily_halted"] and e.s["daily_pnl"] == -11
    e.request_stop()
    with pytest.raises(ValueError, match="DAILY_HALTED"):
        await approve(e)
    assert e.s["daily_halted"]


async def test_session_expiry_disarms_and_requests_owned_cancel(rig, monkeypatch):
    e, b = rig
    await approve(e)
    await e.submit("BUY", 1, 50, ["test"])
    monkeypatch.setattr("backend.app.live.utcnow", lambda: NOW + timedelta(days=1))
    await e.step()
    assert not e.s["armed"] and e.s["block"] == "LIVE_SESSION_EXPIRED"
    assert len(e.executor.cancels) == 1


async def test_stale_command_never_executes(rig):
    e, b = rig
    e.db.enqueue("expired", {"action": "live_resume"})
    await e.command(
        {"id": "expired", "created": iso(NOW - timedelta(seconds=31)), "payload": {"action": "live_resume"}}
    )
    assert e.db.command("expired")["result"] == "COMMAND_EXPIRED"
    assert not e.s["armed"]


@pytest.mark.parametrize("status", [400, 401, 403, 429, 409, 500])
async def test_official_write_contract_no_retries(status):
    seen = []

    def handler(r):
        seen.append(r)
        assert r.headers["x-tossinvest-account"] == "3"
        return httpx.Response(status, json={"result": {"orderId": "broker"}})

    c = Settings(_env_file=None, toss_account_seq="3")
    client = TossClient(c, httpx.MockTransport(handler))

    async def token():
        return "mock-token"

    client.token = token
    execution = TossExecution(client, lambda *_: True)
    order = {
        "client_order_id": "test-unique-id",
        "symbol": "SOXL",
        "side": "BUY",
        "quantity": 1,
        "limit_price": 50.01,
    }
    with pytest.raises(BrokerError):
        await execution.submit(order)
    assert len(seen) == 1
    assert json.loads(seen[0].content) == {
        "clientOrderId": "test-unique-id",
        "symbol": "SOXL",
        "side": "BUY",
        "quantity": "1",
        "price": "50.01",
        "orderType": "LIMIT",
        "timeInForce": "DAY",
        "confirmHighValueOrder": False,
    }
    await client.close()


async def test_dispatch_gate_after_auth_and_queue_wait():
    seen = []
    client = TossClient(
        Settings(_env_file=None, toss_account_seq="3"),
        httpx.MockTransport(
            lambda r: seen.append(r) or httpx.Response(200, json={"result": {"orderId": "x"}})
        ),
    )
    armed = True

    async def token():
        nonlocal armed
        armed = False
        return "mock"

    client.token = token
    x = TossExecution(client, lambda *_: armed)
    with pytest.raises(WriteRejected, match="NOT_AUTHORIZED"):
        await x.submit(
            {"client_order_id": "x", "symbol": "SOXL", "side": "BUY", "quantity": 1, "limit_price": 50}
        )
    assert seen == []
    await client.close()


def test_live_api_confirmation_origin_validation_and_private_fields(config, store):
    config.database_url = str(store.engine.url)
    engine = TradingEngine(config, store)
    engine.persist()
    with TestClient(create_app(config)) as client:
        assert client.get("/api/live").json()["armed"] is False

        assert "account_hash" not in live_public(store)
        assert client.post("/api/live/arm", json={}).status_code == 403
        assert (
            client.post(
                "/api/live/review",
                headers=HEADERS,
                json={"budget_usd": 100, "max_order_usd": 200, "max_daily_loss_usd": 1},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/live/arm",
                headers=HEADERS,
                json={
                    "token": "x" * 32,
                    "account_last4": "1234",
                    "confirmation": "yes",
                    "acknowledge_risk": True,
                },
            ).status_code
            == 422
        )
        assert (
            client.post("/api/live/control", headers=HEADERS, json={"action": "live_cancel"}).status_code
            == 422
        )
        # A normal paper start cannot arm real trading.
        assert client.post("/api/control", headers=HEADERS, json={"action": "start"}).status_code == 202
        assert client.get("/api/live").json()["armed"] is False


async def test_paused_entries_still_exit_owned_position_on_stop_loss(rig):
    e, b = rig
    await approve(e)
    buy = await e.submit("BUY", 1, 50, ["test"])
    b.remote[buy["broker_order_id"]] = remote(buy, 1, 50, "FILLED", 0, 0)
    b.quantity = 1
    await e.synchronize()
    e.s["paused"] = True
    e.market["quotes"]["SOXL"].update(bid=49, ask=49.01)
    e.history["SOXL"] = [Bar("SOXL", iso(NOW - timedelta(seconds=10)), 49, 49, 49, 49, 1000)]
    await e.decide()
    assert len(e.executor.submits) == 2
    assert e.executor.submits[-1]["side"] == "SELL"
    assert e.executor.submits[-1]["quantity"] == 1
    assert e.executor.submits[-1]["reason"] == ["STOP_LOSS_ON_CLOSE"]


async def test_daily_halt_cancels_partial_buy_remainder(rig):
    e, b = rig
    await approve(e)
    o = await e.submit("BUY", 1, 50, ["test"])
    o["quantity"] = 2
    b.remote[o["broker_order_id"]] = remote(o, 1, 50, "PARTIAL_FILLED", 0, 0)
    b.quantity = 1
    e.market["quotes"]["SOXL"].update(bid=39, ask=39.01)
    await e.step()
    assert e.s["daily_halted"]
    assert e.executor.cancels == [o["broker_order_id"]]
    assert len(e.executor.submits) == 1


@pytest.mark.parametrize(
    "condition", ["oversize", "daily_entries", "loss_streak", "fees", "stale_sync", "disconnected", "kill"]
)
async def test_dispatch_risk_guards(rig, condition):
    e, b = rig
    await approve(e)
    if condition == "daily_entries":
        e.s["daily_entries"] = 3
    if condition == "loss_streak":
        e.s["loss_streak"] = 3
    if condition == "fees":
        e.s["fees_pending"] = True
    if condition == "stale_sync":
        e.s["sync_at"] = iso(NOW - timedelta(seconds=21))
    if condition == "disconnected":
        e.market["ws_status"] = "DISCONNECTED"
    if condition == "kill":
        e.market["kill_level"] = 2
    o = await e.submit("BUY", 10 if condition == "oversize" else 1, 50, ["test"])
    assert o["status"] == "REJECTED" and not e.executor.submits


async def test_real_adapter_mock_success_cancel_chain_and_timeout():
    seen = []

    def handler(r):
        seen.append(r)
        if r.url.path.endswith("/cancel"):
            assert json.loads(r.content) == {}
            return httpx.Response(200, json={"result": {"orderId": "cancel-id"}})
        return httpx.Response(200, json={"result": {"orderId": "original-id"}})

    client = TossClient(Settings(_env_file=None, toss_account_seq="3"), httpx.MockTransport(handler))

    async def token():
        return "mock"

    client.token = token
    adapter = TossExecution(client, lambda *_: True)
    o = {"client_order_id": "x", "symbol": "SOXL", "side": "BUY", "quantity": 1, "limit_price": 50}
    result = await adapter.submit(o)
    cancellation = await adapter.cancel({**o, "broker_order_id": result["orderId"]})
    assert cancellation["orderId"] == "cancel-id"
    assert seen[-1].url.path == "/api/v1/orders/original-id/cancel"
    assert len(seen) == 2
    await client.close()
