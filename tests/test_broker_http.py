"""Shared client migration: isolated credentials, transports, locks and no broker."""
import asyncio
import hashlib
import time
from contextlib import suppress

import httpx
import pytest

import backend.app.broker_http as shared
from backend.app.broker_coordination import CoordinationError
from backend.app.broker_http import HTTPPolicy, rate_group
from backend.app.config import Settings
from backend.app.toss import BrokerError, TossClient, TossStream

BASE = "https://openapi.tossinvest.com"


@pytest.fixture
def clients(tmp_path, monkeypatch):
    # Real filesystem/process coordination; remove rate delays except in tests
    # specifically exercising a queued request. Production policy stays fixed.
    monkeypatch.setattr(shared, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(shared, "GROUP_INTERVALS", dict.fromkeys(shared.GROUP_INTERVALS, 0))
    opened = []

    def make(handler, **policy):
        config = Settings(_env_file=None, toss_client_id="test-id",
                          toss_client_secret="test-secret", toss_account_seq="test-account")
        client = TossClient(
            config, transport=httpx.MockTransport(handler),
            coordination=HTTPPolicy(tmp_path / "shared", "boot-test", **policy))
        opened.append(client)
        return client

    yield make
    # All tests close their clients, including error cases.
    assert all(client.http.is_closed for client in opened)


async def test_two_clients_share_one_token_and_replace_a_401_generation(clients):
    calls, issued, reads = [], 0, 0

    async def handler(request):
        nonlocal issued, reads
        calls.append(request)
        if request.url.path == "/oauth2/token":
            issued += 1
            assert request.headers["content-type"] == "application/x-www-form-urlencoded"
            assert request.content == b"grant_type=client_credentials&client_id=test-id&client_secret=test-secret"
            await asyncio.sleep(0.01)
            return httpx.Response(200, json={"access_token": f"token-{issued}", "expires_in": 3600})
        assert request.headers["X-Tossinvest-Account"] == "test-account"
        reads += 1
        if reads == 1:
            return httpx.Response(401)
        assert request.headers["authorization"] == "Bearer token-2"
        return httpx.Response(200, json={"result": {"cash": 10}})

    first, second = clients(handler), clients(handler)
    try:
        assert await asyncio.gather(first.token(), second.token()) == ["token-1"] * 2
        assert issued == 1
        assert await first.get("buying-power", account=True) == {"cash": 10}
        assert await second.token() == "token-2"
        assert issued == 2 and reads == 2
        assert first._token == second._token == ""  # No independent legacy cache.
    finally:
        await first.close()
        await second.close()


@pytest.mark.parametrize("method,path,extensions", [
    ("POST", "/oauth2/token", {}),
    ("POST", "/api/v1/orders", {}),
    ("DELETE", "/api/v1/conditional-orders/test", {"broker_before_send": lambda: True}),
    ("GET", "/api/v1/unknown", {}),
    ("GET", "https://example.invalid/api/v1/prices", {}),
    ("GET", "/api/v1/orders/a%2Fcancel", {}),
    ("GET", BASE + "/api/v1/prices#fragment", {}),
])
async def test_unsupported_or_ungated_requests_do_not_issue_a_token(clients, method, path, extensions):
    sent = []
    c = clients(lambda request: sent.append(request))
    try:
        with pytest.raises(CoordinationError):
            await c.http.request(method, path, extensions=extensions)
        assert sent == []
    finally:
        await c.close()


@pytest.mark.parametrize("status", [200, 401, 404, 409, 429, 503])
async def test_post_response_is_returned_once_without_retry(clients, status):
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
        return httpx.Response(status, json={"result": {"orderId": "fake-id"}})

    c = clients(handler)
    try:
        request = c.http.build_request("POST", "/api/v1/orders", json={"test": True},
                                       extensions={"broker_before_send": lambda: True})
        response = await c.http.send(request)
        assert response.status_code == status
        assert len(sent) == 2 and request.extensions["broker_dispatched"] is True
        assert "broker_token_generation" in request.extensions
        with pytest.raises(CoordinationError, match="ALREADY_DISPATCHED"):
            await c.http.send(request)
        assert len(sent) == 2
    finally:
        await c.close()


async def test_gate_rechecked_after_wait_and_disabled_order_never_sent(clients, monkeypatch):
    sent = []
    allowed = True

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})

    monkeypatch.setattr(shared, "GLOBAL_INTERVAL", 0.12)
    c = clients(handler)
    try:
        await c.token()
        pending = asyncio.create_task(c.http.post(
            "/api/v1/orders", json={}, extensions={"broker_before_send": lambda: allowed}))
        await asyncio.sleep(0.025)
        allowed = False
        with pytest.raises(CoordinationError, match="PRE_DISPATCH_REJECTED"):
            await pending
        assert [r.url.path for r in sent] == ["/oauth2/token"]
    finally:
        await c.close()


async def test_post_cancellation_is_ambiguous_and_never_replayed(clients):
    started, sent = asyncio.Event(), []

    async def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
        started.set()
        await asyncio.Event().wait()

    c = clients(handler)
    try:
        request = c.http.build_request(
            "POST", "/api/v1/orders", json={}, extensions={"broker_before_send": lambda: True})
        pending = asyncio.create_task(c.http.send(request))
        await asyncio.wait_for(started.wait(), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert request.extensions["broker_dispatched"] is True
        with pytest.raises(CoordinationError, match="ALREADY_DISPATCHED"):
            await c.http.send(request)
        assert len(sent) == 2
        assert not list(c._coordinated_http.policy.root.glob("*.foreground-*"))
        assert await c.token() == "token"
    finally:
        await c.close()


async def test_foreground_operation_blocks_background_between_individual_reads(clients):
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
        return httpx.Response(200, json={"result": {}})

    front, back = clients(handler), clients(handler, priority="background")
    pending = None
    try:
        async with front._coordinated_http.foreground_operation(deadline=time.monotonic() + 1):
            await front.prices()
            pending = asyncio.create_task(back.prices())
            await asyncio.sleep(0.04)
            assert not pending.done() and len(sent) == 2
            await front.accounts()
            assert len(sent) == 3
        assert await pending == {}
        assert len(sent) == 4
    finally:
        if pending and not pending.done():
            pending.cancel()
            with suppress(asyncio.CancelledError):
                await pending
        await front.close()
        await back.close()


async def test_shared_receipt_is_body_completion_before_cache_work(clients, monkeypatch):
    raw = b'{"result":{"candles":[]}}'

    def handler(request):
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
        return httpx.Response(200, content=raw)

    c = clients(handler)
    try:
        monkeypatch.setattr("backend.app.toss.utcnow", lambda: pytest.fail("Must use buffered receipt"))
        result, receipt = await c._get_result("candles", with_receipt=True)
        assert result == {"candles": []}
        assert receipt["payload_sha256"] == hashlib.sha256(raw).hexdigest()
        assert receipt["received_at"].endswith("+00:00")
    finally:
        await c.close()


async def test_deadline_cleans_foreground_marker_and_does_not_fall_back(clients):
    sent = []

    async def handler(request):
        sent.append(request)
        await asyncio.Event().wait()

    c = clients(handler, request_timeout=0.03)
    try:
        with pytest.raises(BrokerError, match="BROKER_AUTH_OUTCOME_UNKNOWN"):
            await c.prices()
        assert len(sent) == 1  # One auth attempt, no local-token fallback.
        assert not list(c._coordinated_http.policy.root.glob("*.foreground-*"))
    finally:
        await c.close()


async def test_shared_ws_invalid_callbacks_are_blocked_before_auth(clients):
    sent = []
    c = clients(lambda request: sent.append(request))
    try:
        with pytest.raises(BrokerError, match="WS_INVALID_CALLBACKS"):
            await TossStream(c).run(None, None, None)
        assert sent == []
    finally:
        await c.close()


async def test_default_client_does_not_enable_shared_files_or_change_auth(monkeypatch):
    monkeypatch.setattr(shared, "BrokerHTTP", lambda *a, **k: pytest.fail("No implicit opt-in"))
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "legacy-token", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer legacy-token"
        return httpx.Response(200, json={"result": {"legacy": True}})

    c = TossClient(Settings(_env_file=None, toss_client_id="fake", toss_client_secret="fake"),
                   transport=httpx.MockTransport(handler))
    try:
        assert await c.prices() == {"legacy": True}
        assert await c.token() == "legacy-token"
        assert c._coordinated_http is None and len(sent) == 2
    finally:
        await c.close()


def test_route_groups_distinguish_broker_quotas():
    checks = [
        ("GET", "/api/v1/stocks/all", "STOCK_ALL"),
        ("GET", "/api/v1/stocks/SOXL/warnings", "STOCK"),
        ("GET", "/api/v1/stocks/005930/investor-trading", "STOCK_TRADING_TREND"),
        ("GET", "/api/v1/candles", "MARKET_DATA_CHART"),
        ("GET", "/api/v1/market-indicators/KOSPI/candles", "MARKET_INDICATOR_CHART"),
        ("GET", "/api/v1/market-indicators/KOSPI/investor-trading", "MARKET_INDICATOR"),
        ("GET", "/api/v1/orders/test", "ORDER_HISTORY"),
        ("POST", "/api/v1/orders/test/cancel", "ORDER"),
    ]
    for method, path, expected in checks:
        assert rate_group(httpx.Request(method, BASE + path)) == expected


@pytest.mark.parametrize("priority,seconds", [
    ("background", 2.1), ("foreground", 10.1), ("foreground", float("nan")),
    ("foreground", True), ("foreground", 0), ("unknown", 1),
])
def test_invalid_policy_is_rejected_before_credentials_or_files(tmp_path, priority, seconds):
    with pytest.raises(CoordinationError, match="INVALID_HTTP_COORDINATION_POLICY"):
        HTTPPolicy(tmp_path / "unused", "boot", priority, seconds)
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize("headers,extensions", [
    ({"Host": "example.invalid"}, {}),
    ({}, {"sni_hostname": "example.invalid"}),
    ({}, {"trace": lambda *a: None}),
])
async def test_network_overrides_are_rejected_before_auth(clients, headers, extensions):
    sent = []
    c = clients(lambda request: sent.append(request))
    try:
        with pytest.raises(CoordinationError, match="OVERRIDE_NOT_ALLOWED"):
            await c.http.get("/api/v1/prices", headers=headers, extensions=extensions)
        assert sent == []
    finally:
        await c.close()


async def test_redirect_cannot_replay_post_even_if_caller_requests_redirects(clients):
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
        return httpx.Response(307, headers={"location": "/api/v1/orders/other/modify"})

    c = clients(handler)
    try:
        with pytest.raises(CoordinationError, match="ALREADY_DISPATCHED"):
            await c.http.post("/api/v1/orders", json={}, follow_redirects=True,
                              extensions={"broker_before_send": lambda: True})
        assert len(sent) == 2
    finally:
        await c.close()


async def test_get_transport_retry_reuses_token_within_one_deadline(clients, monkeypatch):
    issued, reads, deadlines = 0, 0, []

    def handler(request):
        nonlocal issued, reads
        if request.url.path == "/oauth2/token":
            issued += 1
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
        reads += 1
        deadlines.append(request.extensions["broker_deadline"])
        if reads == 1:
            raise httpx.ReadError("Sensitive raw error must not escape")
        return httpx.Response(200, json={"result": {}})

    monkeypatch.setattr("backend.app.toss.random.random", lambda: 0)
    c = clients(handler)
    try:
        assert await c.prices() == {}
        assert issued == 1 and reads == 2
        assert deadlines[0] == deadlines[1]
    finally:
        await c.close()


async def test_lost_auth_reply_is_not_retried_by_get(clients):
    sent = []

    def handler(request):
        sent.append(request)
        raise httpx.ReadError("secret response lost")

    c = clients(handler)
    try:
        with pytest.raises(BrokerError, match="^BROKER_AUTH_OUTCOME_UNKNOWN$"):
            await c.prices()
        assert len(sent) == 1
        assert not list(c._coordinated_http.policy.root.glob("*.token.json"))
    finally:
        await c.close()


@pytest.mark.parametrize("retry", ["3600", "not-seconds", "nan", "inf", "-1"])
async def test_retry_after_cannot_extend_shared_operation_deadline(clients, retry):
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
        return httpx.Response(429, headers={"Retry-After": retry})

    c = clients(handler, request_timeout=0.2)
    try:
        with pytest.raises(BrokerError, match="^COORDINATION_DEADLINE$"):
            await asyncio.wait_for(c.prices(), timeout=0.5)
        assert len(sent) == 2
    finally:
        await c.close()


@pytest.mark.parametrize("kind", ["coroutine", "generator", "callable"])
async def test_known_async_gate_rejected_before_auth(clients, kind):
    async def coroutine():
        return True

    async def generator():
        yield True

    class AsyncCallable:
        async def __call__(self):
            return True

    gate = {"coroutine": coroutine, "generator": generator, "callable": AsyncCallable()}[kind]
    sent = []
    c = clients(lambda request: sent.append(request))
    try:
        with pytest.raises(CoordinationError, match="PRE_DISPATCH_MUST_BE_SYNCHRONOUS"):
            await c.http.post("/api/v1/orders", json={}, extensions={"broker_before_send": gate})
        assert sent == []
    finally:
        await c.close()


@pytest.mark.parametrize("change", ["host", "sni", "path", "account", "body"])
async def test_request_changed_while_queued_or_by_gate_never_reaches_raw_post(clients, change):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})

    c = clients(handler)
    request = c.http.build_request("POST", "/api/v1/orders", json={"quantity": 1})
    try:
        def gate():
            if change == "host":
                request.headers["host"] = "example.invalid"
            elif change == "sni":
                request.extensions["sni_hostname"] = "example.invalid"
            elif change == "path":
                request.url = httpx.URL(BASE + "/api/v1/conditional-orders")
            elif change == "account":
                request.headers["X-Tossinvest-Account"] = "different-account"
            else:
                request.stream = httpx.ByteStream(b'{"quantity":100}')
            return True

        request.extensions["broker_before_send"] = gate
        with pytest.raises(CoordinationError):
            await c.http.send(request)
        assert [item.url.path for item in sent] == ["/oauth2/token"]
    finally:
        await c.close()
