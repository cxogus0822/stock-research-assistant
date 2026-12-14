"""Manual shared writes with synthetic accounts, MockTransport, and temporary locks."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.app.config import Settings
from backend.app.korean_manual_broker import ManualBroker, OrderRejected, OrderUncertain
from backend.app.toss import TossClient
from backend.app.us_manual_orders import USManualBroker
from tests.test_coordinated_writes import auth_response
from tests.test_coordinated_writes import client_factory as client_factory


def payload(market):
    return dict(clientOrderId="manual-" + "a" * 24, symbol="005930" if market == "KR" else "AAPL",
                side="BUY", orderType="LIMIT", timeInForce="DAY", quantity="1",
                price="10000" if market == "KR" else "100")


def broker_for(client, market="KR"):
    kind = ManualBroker if market == "KR" else USManualBroker
    broker = kind(dict(enabled=True, max_order_krw=1_000_000, max_order_usd=500), settings=client.c)
    broker.client = client
    return broker


async def write(broker, action, market="KR", *, guard):
    if action == "submit":
        return await broker.submit(payload(market), before_send=guard)
    return await broker.cancel("owned-order", before_send=guard)


@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("action", ["submit", "cancel"])
async def test_shared_wire_contract_checks_service_gate_and_uses_one_auth(client_factory, market, action):
    sent, checks = [], []
    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return auth_response()
        assert len(checks) >= 2
        assert request.headers["X-Tossinvest-Account"] == "fake-account"
        assert request.headers["Authorization"] == "Bearer fake-token"
        assert request.url.path == ("/api/v1/orders" if action == "submit"
                                    else "/api/v1/orders/owned-order/cancel")
        assert json.loads(request.content) == (payload(market) if action == "submit" else {})
        return httpx.Response(200, json={"result": {"orderId": "accepted-order",
                                                   "clientOrderId": payload(market)["clientOrderId"]}})
    client = client_factory(handler)
    broker = broker_for(client, market)
    def guard():
        checks.append(len(sent))
        return True
    try:
        if action == "cancel":
            broker.controls["enabled"] = False
        assert (await write(broker, action, market, guard=guard))["orderId"] == "accepted-order"
        assert len(sent) == 2 and checks[0] == 0
    finally:
        await client.close()


@pytest.mark.parametrize("phase", ["auth", "rate"])
@pytest.mark.parametrize("change", ["controls", "settings", "account", "revoked"])
async def test_binding_changes_during_shared_wait_prevent_post(client_factory, monkeypatch, phase, change):
    waiting, resume = asyncio.Event(), asyncio.Event()
    sent, approved = [], True
    async def handler(request):
        sent.append(request)
        assert request.url.path == "/oauth2/token"
        if phase == "auth":
            waiting.set()
            await resume.wait()
        return auth_response()
    client = client_factory(handler)
    broker = broker_for(client)
    if phase == "rate":
        coordinator = client._coordinated_http.coordinator
        original = coordinator._permit
        async def permit(group, *, deadline, priority):
            if group == "ORDER":
                waiting.set()
                await resume.wait()
            return await original(group, deadline=deadline, priority=priority)
        monkeypatch.setattr(coordinator, "_permit", permit)
    task = asyncio.create_task(write(broker, "submit", guard=lambda: approved))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        if change == "controls":
            broker.controls["enabled"] = False
        elif change == "settings":
            broker.settings = broker.settings.model_copy()
        elif change == "account":
            broker.settings.toss_account_seq = "another-account"
        else:
            approved = False
        resume.set()
        with pytest.raises(OrderRejected, match="PRE_DISPATCH_REJECTED"):
            await task
        assert len(sent) == 1
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await client.close()


@pytest.mark.parametrize("case", ["false", "error", "awaitable", "truthy"])
async def test_bad_service_guard_fails_before_authentication(client_factory, case):
    sent = []
    client = client_factory(lambda request: sent.append(request))
    broker = broker_for(client)
    async def async_yes():
        return True
    def guard():
        if case == "error":
            raise ValueError("private-error")
        if case == "awaitable":
            return async_yes()
        return 1 if case == "truthy" else False
    try:
        with pytest.raises(OrderRejected, match="MANUAL_NOT_AUTHORIZED"):
            await write(broker, "submit", guard=guard)
        assert sent == []
    finally:
        await client.close()


@pytest.mark.parametrize("action", ["submit", "cancel"])
@pytest.mark.parametrize("phase", ["auth", "order"])
async def test_lost_response_never_retries_and_classifies_dispatch_boundary(client_factory, action, phase):
    sent = []
    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token" and phase != "auth":
            return auth_response()
        raise httpx.ReadError("synthetic lost response", request=request)
    client = client_factory(handler)
    try:
        error = OrderRejected if phase == "auth" else OrderUncertain
        with pytest.raises(error):
            await write(broker_for(client), action, guard=lambda: True)
        assert len(sent) == (1 if phase == "auth" else 2)
    finally:
        await client.close()


@pytest.mark.parametrize("action", ["submit", "cancel"])
async def test_cancellation_after_dispatch_is_not_replayed(client_factory, action):
    sent, started = [], asyncio.Event()
    async def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return auth_response()
        started.set()
        await asyncio.Event().wait()
    client = client_factory(handler)
    task = asyncio.create_task(write(broker_for(client), action, guard=lambda: True))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(sent) == 2
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await client.close()


@pytest.mark.parametrize("action", ["submit", "cancel"])
@pytest.mark.parametrize("revoke", [False, True])
async def test_legacy_transport_also_rechecks_supplied_service_guard_after_auth(action, revoke):
    sent, allowed = [], True
    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"result": {
            "orderId": "accepted-order", "clientOrderId": payload("KR")["clientOrderId"],
        }})
    client = TossClient(Settings(_env_file=None, toss_account_seq="synthetic-account"),
                        transport=httpx.MockTransport(handler))
    async def token():
        nonlocal allowed
        allowed = not revoke
        return "synthetic-token"
    client.token = AsyncMock(side_effect=token)
    broker = broker_for(client)
    try:
        if revoke:
            with pytest.raises(OrderRejected, match="MANUAL_NOT_AUTHORIZED"):
                await write(broker, action, guard=lambda: allowed)
            assert sent == []
        else:
            assert (await write(broker, action, guard=lambda: allowed))["orderId"] == "accepted-order"
            assert len(sent) == 1
        client.token.assert_awaited_once()
    finally:
        await client.close()
