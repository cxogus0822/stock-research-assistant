"""Shared write migration, fake broker only; no service or production ledger."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

import backend.app.broker_http as shared
from backend.app.broker_http import HTTPPolicy
from backend.app.config import Settings
from backend.app.korean_manual_broker import ManualBroker, OrderRejected
from backend.app.live import LiveEngine, identity
from backend.app.live_broker import TossExecution, WriteRejected
from backend.app.toss import BrokerError, TossClient
from backend.app.us_manual_orders import USManualBroker


@pytest.fixture
def client_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(shared, "GROUP_INTERVALS", dict.fromkeys(shared.GROUP_INTERVALS, 0))
    clients = []

    def make(handler):
        config = Settings(_env_file=None, toss_client_id="fake-write-id",
                          toss_client_secret="fake-write-secret", toss_account_seq="fake-account")
        client = TossClient(config, transport=httpx.MockTransport(handler),
                            coordination=HTTPPolicy(tmp_path / "shared", "fake-boot"))
        # A migrated writer must not issue a separate token request at all.
        client.token = AsyncMock(side_effect=AssertionError("INDEPENDENT_AUTH_FORBIDDEN"))
        clients.append(client)
        return client

    yield make
    assert all(client.http.is_closed for client in clients)
    for client in clients:
        client.token.assert_not_awaited()


def intent():
    return dict(id="local-intent", client_order_id="fake-client-id", symbol="SOXL", side="BUY",
                quantity=1, limit_price=50.01, broker_order_id="owned-original", reason=["STRATEGY"])


def auth_response():
    return httpx.Response(200, json={"access_token": "fake-token", "expires_in": 3600})


@pytest.mark.parametrize("action", ["submit", "cancel"])
@pytest.mark.parametrize("failure", ["false", "raise", "awaitable", "truthy", "missing_account"])
async def test_initial_rejection_never_authenticates(client_factory, action, failure):
    sent = []
    client = client_factory(lambda request: sent.append(request))

    async def async_gate():
        return True

    def gate(*_):
        if failure == "raise":
            raise ValueError("must not escape")
        if failure == "awaitable":
            return async_gate()
        return {"false": False, "truthy": 1, "missing_account": True}.get(failure)

    if failure == "missing_account":
        client.c.toss_account_seq = ""
    try:
        with pytest.raises(WriteRejected, match="LIVE_NOT_AUTHORIZED"):
            await getattr(TossExecution(client, gate), action)(intent())
        assert sent == []
    finally:
        await client.close()


@pytest.mark.parametrize("phase", ["auth", "rate"])
@pytest.mark.parametrize("mutation", ["quantity", "price", "account", "kill", "cancel_id"])
async def test_authority_changes_during_waits_prevent_dispatch(client_factory, monkeypatch, phase, mutation):
    waiting, resume = asyncio.Event(), asyncio.Event()
    sent = []
    current = intent()
    armed = True

    async def handler(request):
        sent.append(request)
        assert request.url.path == "/oauth2/token"
        if phase == "auth":
            waiting.set()
            await resume.wait()
        return auth_response()

    client = client_factory(handler)
    if phase == "rate":
        coordinator = client._coordinated_http.coordinator
        original = coordinator._permit

        async def permit(group, *, deadline, priority):
            if group == "ORDER":
                waiting.set()
                await resume.wait()
            return await original(group, deadline=deadline, priority=priority)

        monkeypatch.setattr(coordinator, "_permit", permit)
    adapter = TossExecution(client, lambda *_: armed)
    action = "cancel" if mutation == "cancel_id" else "submit"
    task = asyncio.create_task(getattr(adapter, action)(current))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        if mutation == "quantity":
            current["quantity"] = 2
        elif mutation == "price":
            current["limit_price"] = 49.99
        elif mutation == "account":
            client.c.toss_account_seq = "different-account"
        elif mutation == "kill":
            armed = False
        else:
            current["broker_order_id"] = "different-original"
        resume.set()
        with pytest.raises(WriteRejected, match="PRE_DISPATCH_REJECTED"):
            await task
        assert [request.url.path for request in sent] == ["/oauth2/token"]
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await client.close()


async def test_gate_cannot_mutate_the_authorized_intent_at_dispatch(client_factory):
    sent, authenticated = [], False
    current = intent()

    def handler(request):
        nonlocal authenticated
        sent.append(request)
        assert request.url.path == "/oauth2/token"
        authenticated = True
        return auth_response()

    def gate(order, action):
        if authenticated:
            order["quantity"] = 2
        return True

    client = client_factory(handler)
    try:
        with pytest.raises(WriteRejected, match="PRE_DISPATCH_REJECTED"):
            await TossExecution(client, gate).submit(current)
        assert [request.url.path for request in sent] == ["/oauth2/token"]
    finally:
        await client.close()


async def test_owned_cancellation_remains_available_while_disarmed(client_factory):
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return auth_response()
        assert request.url.path == "/api/v1/orders/owned-original/cancel"
        assert request.headers["X-Tossinvest-Account"] == "fake-account"
        assert request.headers["Authorization"] == "Bearer fake-token"
        assert json.loads(request.content) == {}
        return httpx.Response(200, json={"result": {"orderId": "cancel-receipt"}})

    client = client_factory(handler)
    adapter = TossExecution(client, lambda order, action: action == "cancel" and
                            order["broker_order_id"] == "owned-original")
    try:
        with pytest.raises(WriteRejected):
            await adapter.submit(intent())
        assert sent == []
        result = await adapter.cancel(intent())
        assert result["orderId"] == "cancel-receipt"
        assert [request.url.path for request in sent] == [
            "/oauth2/token", "/api/v1/orders/owned-original/cancel"]
    finally:
        await client.close()


@pytest.mark.parametrize("status", [200, 400, 401, 403, 404, 422, 429, 409, 500, 503])
async def test_response_classification_and_wire_contract_never_retry(client_factory, status):
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return auth_response()
        assert request.headers["X-Tossinvest-Account"] == "fake-account"
        assert request.headers["Authorization"] == "Bearer fake-token"
        assert json.loads(request.content) == dict(
            clientOrderId="fake-client-id", symbol="SOXL", side="BUY", orderType="LIMIT",
            timeInForce="DAY", quantity="1", price="50.01", confirmHighValueOrder=False)
        return httpx.Response(status, json={"result": {"orderId": "fake-order"}})

    client = client_factory(handler)
    try:
        adapter = TossExecution(client, lambda *_: True)
        if status == 200:
            assert (await adapter.submit(intent()))["orderId"] == "fake-order"
        else:
            with pytest.raises(BrokerError) as raised:
                await adapter.submit(intent())
            assert isinstance(raised.value, WriteRejected) == (status in {400, 401, 403, 404, 422, 429})
        assert [request.url.path for request in sent] == ["/oauth2/token", "/api/v1/orders"]
    finally:
        await client.close()


@pytest.mark.parametrize("action", ["submit", "cancel"])
async def test_response_loss_after_dispatch_is_unknown_without_retry(client_factory, action):
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return auth_response()
        raise httpx.ReadError("fake response lost", request=request)

    client = client_factory(handler)
    try:
        with pytest.raises(BrokerError, match="ORDER_OUTCOME_UNKNOWN") as raised:
            await getattr(TossExecution(client, lambda *_: True), action)(intent())
        assert not isinstance(raised.value, WriteRejected)
        assert len(sent) == 2 and sent[-1].extensions["broker_dispatched"] is True
    finally:
        await client.close()


async def test_auth_response_loss_never_dispatches_or_retries(client_factory):
    sent = []

    def handler(request):
        sent.append(request)
        assert request.url.path == "/oauth2/token"
        raise httpx.ReadError("fake auth response lost", request=request)

    client = client_factory(handler)
    try:
        with pytest.raises(WriteRejected, match="BROKER_AUTH_OUTCOME_UNKNOWN"):
            await TossExecution(client, lambda *_: True).submit(intent())
        assert len(sent) == 1
    finally:
        await client.close()


async def test_task_cancellation_after_dispatch_is_not_replayed(client_factory):
    started = asyncio.Event()
    sent = []

    async def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return auth_response()
        started.set()
        await asyncio.Event().wait()

    client = client_factory(handler)
    task = asyncio.create_task(TossExecution(client, lambda *_: True).submit(intent()))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(sent) == 2 and sent[-1].extensions["broker_dispatched"] is True
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await client.close()


@pytest.mark.parametrize("broker_type,code,price", [(ManualBroker, "005930", "10000"),
                                                  (USManualBroker, "AAPL", "100")])
@pytest.mark.parametrize("action", ["submit", "cancel"])
async def test_manual_writes_without_service_guard_reject_before_auth(client_factory, broker_type, code, price, action):
    sent = []
    client = client_factory(lambda request: sent.append(request))
    controls = dict(enabled=True, max_order_krw=1_000_000, max_order_usd=500)
    broker = broker_type(controls, settings=client.c)
    broker.client = client
    payload = dict(clientOrderId="manual-" + "a" * 24, symbol=code, side="BUY",
                   orderType="LIMIT", timeInForce="DAY", quantity="1", price=price)
    try:
        with pytest.raises(OrderRejected, match="MANUAL_DISPATCH_GUARD_REQUIRED"):
            if action == "submit":
                await broker.submit(payload)
            else:
                controls["enabled"] = False  # Explicit migration block, not the enabled switch.
                await broker.cancel("owned-original")
        assert sent == []
    finally:
        await client.close()


@pytest.mark.parametrize("replacement", ["changed_broker_id", "same_fields", "duplicate", "removed"])
async def test_authoritative_order_replacement_during_auth_revokes_cancel(client_factory, store, replacement):
    waiting, resume = asyncio.Event(), asyncio.Event()
    sent = []

    async def handler(request):
        sent.append(request)
        assert request.url.path == "/oauth2/token"
        waiting.set()
        await resume.wait()
        return auth_response()

    client = client_factory(handler)
    live = LiveEngine(client.c, store, client, {}, {})
    owned = intent()
    live.s.update(account_verified=True, account_hash=identity(client.c.toss_account_seq), orders=[owned])
    assert live.s["armed"] is False and live.write_gate(owned, "cancel") is True
    assert live.write_gate(dict(owned), "cancel") is False
    task = asyncio.create_task(live.executor.cancel(owned))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        updated = dict(owned)
        if replacement == "changed_broker_id":
            updated["broker_order_id"] = "not-the-original"
        live.s["orders"] = ([] if replacement == "removed" else
                            [owned, updated] if replacement == "duplicate" else [updated])
        resume.set()
        with pytest.raises(WriteRejected, match="PRE_DISPATCH_REJECTED"):
            await task
        assert [request.url.path for request in sent] == ["/oauth2/token"]
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await client.close()
