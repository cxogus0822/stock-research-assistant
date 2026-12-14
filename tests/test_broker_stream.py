"""Coordinated stream tests use private files and fake HTTP/WS only."""
import asyncio
import json
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from websockets.datastructures import Headers
from websockets.exceptions import InvalidHeader, InvalidStatus
from websockets.http11 import Response

import backend.app.broker_http as shared
import backend.app.broker_stream as streams
from backend.app.broker_coordination import CoordinationError, HandshakeTokenRejected
from backend.app.broker_http import HTTPPolicy
from backend.app.config import Settings
from backend.app.korean_manual_broker import ManualBroker, OrderRejected
from backend.app.toss import TossClient, TossStream
from backend.app.us_manual_orders import USManualBroker


@pytest.fixture
async def clients(tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(shared, "GROUP_INTERVALS", dict.fromkeys(shared.GROUP_INTERVALS, 0))
    opened, requests = [], []

    def make(handler=None, *, secret="fake-secret", timeout=1, priority="foreground"):
        def respond(request):
            requests.append(request)
            if request.url.path == "/oauth2/token":
                return httpx.Response(200, json={"access_token": f"fake-token-{len(requests)}",
                                               "expires_in": 3600})
            return httpx.Response(200, json={"result": {"ok": True}})
        client = TossClient(
            Settings(_env_file=None, toss_client_id="fake-client", toss_client_secret=secret,
                     toss_account_seq="fake-account", symbols=("SOXL",)),
            transport=httpx.MockTransport(handler or respond),
            coordination=HTTPPolicy(tmp_path / "shared", "fake-boot", request_timeout=timeout,
                                    priority=priority))
        opened.append(client)
        return client

    yield make, requests
    for client in opened:
        await client.close()


def make_stream(client):
    return streams.SharedStream(client, TossStream(client).declaration())


class FakeSocket:
    def __init__(self, topics, *, ack=None):
        self.queue = asyncio.Queue()
        self.queue.put_nowait(json.dumps(ack if ack is not None else
                                        {"type": "subscriptions", "subscribed": list(topics), "rejected": []}))
        self.sent, self.closed, self.aborted = [], False, False
        self.transport = SimpleNamespace(abort=self.abort)

    def abort(self):
        self.aborted = True

    async def close(self):
        self.closed = True

    async def send(self, raw):
        self.sent.append(raw)

    async def recv(self):
        value = await self.queue.get()
        if isinstance(value, BaseException):
            raise value
        return value

    def __aiter__(self):
        return self

    async def __anext__(self):
        value = await self.recv()
        if value is None:
            raise StopAsyncIteration
        return value


async def noop(*_):
    pass


async def stop(task):
    task.cancel()
    result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
    assert isinstance(result[0], asyncio.CancelledError)


def install_socket(monkeypatch, socket):
    calls = []

    async def connect(url, **kwargs):
        calls.append((url, kwargs))
        return socket

    monkeypatch.setattr(streams, "_DirectConnect", connect)
    return calls


async def test_reconcile_can_use_shared_rest_and_token_refresh_does_not_reconnect(clients, monkeypatch):
    make, requests = clients
    client, other = make(), make()
    stream = make_stream(client)
    ws = FakeSocket(stream.topics)
    calls = install_socket(monkeypatch, ws)
    connected, received = asyncio.Event(), asyncio.Event()
    statuses = []

    async def status(value):
        statuses.append(value)
        if value == "CONNECTED":
            connected.set()

    async def reconcile():
        assert await other.prices() == {"ok": True}

    async def message(value):
        assert value["topic"] == "trade:us:SOXL"
        received.set()

    task = asyncio.create_task(stream.run(message, status, reconcile))
    try:
        await asyncio.wait_for(connected.wait(), 1)
        coordinator = client._coordinated_http.coordinator
        old = coordinator._read("token.json")
        old["expires_at"] = time.monotonic() + 30
        coordinator._write("token.json", old)
        await other.token()
        ws.queue.put_nowait(json.dumps({"type": "message", "topic": "trade:us:SOXL", "data": {}}))
        await asyncio.wait_for(received.wait(), 1)
        assert len(calls) == 1 and statuses == ["RECONNECTING", "CONNECTED"]
        assert sum(r.url.path == "/oauth2/token" for r in requests) == 2
        url, kwargs = calls[0]
        assert url == streams.URL and kwargs["proxy"] is None and kwargs["open_timeout"] <= 2
        assert kwargs["logger"].propagate is False
    finally:
        await stop(task)
    assert ws.closed and ws.aborted and statuses[-1] == "DISCONNECTED"
    with other._coordinated_http.coordinator.stream_slot():
        pass


async def test_second_stream_even_with_other_credentials_refuses_before_auth(clients, monkeypatch):
    make, requests = clients
    first, second = make(), make(secret="another-key")
    stream = make_stream(first)
    ws = FakeSocket(stream.topics)
    calls = install_socket(monkeypatch, ws)
    connected = asyncio.Event()

    async def status(value):
        if value == "CONNECTED":
            connected.set()

    task = asyncio.create_task(stream.run(noop, status, noop))
    try:
        await asyncio.wait_for(connected.wait(), 1)
        before = len(requests)
        with pytest.raises(CoordinationError, match="STREAM_ALREADY_RUNNING"):
            await make_stream(second).run(noop, noop, noop)
        assert len(requests) == before and len(calls) == 1
    finally:
        await stop(task)


async def test_token_lock_spans_handshake_but_is_released_afterward(clients, monkeypatch):
    make, _ = clients
    first, other = make(), make()
    stream = make_stream(first)
    ws = FakeSocket(stream.topics)
    entered, release = asyncio.Event(), asyncio.Event()

    async def connect(*args, **kwargs):
        entered.set()
        await release.wait()
        return ws

    monkeypatch.setattr(streams, "_DirectConnect", connect)
    connected = asyncio.Event()

    async def status(value):
        if value == "CONNECTED":
            connected.set()

    task = asyncio.create_task(stream.run(noop, status, noop))
    read = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        read = asyncio.create_task(other.prices())
        await asyncio.sleep(.03)
        assert not read.done()
        release.set()
        await asyncio.wait_for(connected.wait(), 1)
        assert await asyncio.wait_for(read, 1) == {"ok": True}
    finally:
        release.set()
        if read and not read.done():
            read.cancel()
            await asyncio.gather(read, return_exceptions=True)
        await stop(task)


async def test_401_invalidates_only_handshake_generation(clients, monkeypatch):
    make, requests = clients
    client = make()
    stream = make_stream(client)
    await client.token()
    old = client._coordinated_http.coordinator._read("token.json")["generation"]

    async def reject(*args, **kwargs):
        raise InvalidStatus(Response(401, "Unauthorized", Headers()))

    monkeypatch.setattr(streams, "_DirectConnect", reject)
    with pytest.raises(HandshakeTokenRejected):
        async with stream.connection():
            pytest.fail("Handshake was rejected")
    assert client._coordinated_http.coordinator._read("token.json") is None
    await client.token()
    assert client._coordinated_http.coordinator._read("token.json")["generation"] != old
    assert len(requests) == 2


@pytest.mark.parametrize("ack", [
    {"type": "subscriptions", "subscribed": [], "rejected": []},
    {"type": "subscriptions", "subscribed": ["trade:us:SOXL"], "rejected": ["bad"]},
    {"type": "subscriptions", "subscribed": ["trade:us:SOXL"] * 2, "rejected": []},
    {"type": "subscriptions", "subscribed": [False], "rejected": []},
])
async def test_bad_ack_is_fatal_even_if_close_fails(clients, monkeypatch, ack):
    make, _ = clients
    client = make()
    stream = make_stream(client)
    ws = FakeSocket(stream.topics, ack=ack)

    async def bad_close():
        raise TimeoutError("sensitive close text")

    ws.close = bad_close
    calls = install_socket(monkeypatch, ws)
    with pytest.raises(CoordinationError, match="WS_SUBSCRIPTION_NOT_CONFIRMED"):
        await asyncio.wait_for(stream.run(noop, noop, noop), 1)
    assert len(calls) == 1 and ws.aborted
    with client._coordinated_http.coordinator.stream_slot():
        pass


@pytest.mark.parametrize("phase", ["status", "reconcile", "message"])
@pytest.mark.parametrize("error", [OSError, TimeoutError])
async def test_application_failures_are_fatal_and_sanitized(clients, monkeypatch, phase, error):
    make, requests = clients
    client = make()
    stream = make_stream(client)
    ws = FakeSocket(stream.topics)
    ws.queue.put_nowait(json.dumps({"type": "message", "topic": "trade:us:SOXL", "data": {}}))
    calls = install_socket(monkeypatch, ws)

    async def fail(*_):
        raise error("private callback text")

    async def status(value):
        if phase == "status" and value == "CONNECTED":
            await fail()

    with pytest.raises(CoordinationError, match="WS_CALLBACK_FAILED"):
        await asyncio.wait_for(stream.run(fail if phase == "message" else noop, status,
                                         fail if phase == "reconcile" else noop), 1)
    assert len(calls) == 1 and len(requests) == 1 and ws.aborted


async def test_keepalive_failure_is_supervised_and_reconnect_closes_first(clients, monkeypatch):
    make, _ = clients
    client = make()
    stream = make_stream(client)
    first, second = FakeSocket(stream.topics), FakeSocket(stream.topics)
    monkeypatch.setattr(streams, "PING_SECONDS", .01)
    monkeypatch.setattr(streams.random, "random", lambda: 0)
    connected_twice, attempts = asyncio.Event(), []
    original_send = first.send

    async def failing_send(raw):
        if raw == "PING":
            raise TimeoutError
        await original_send(raw)

    first.send = failing_send

    async def connect(*_, **kwargs):
        if attempts:
            assert first.aborted and first.closed
        attempts.append(True)
        return first if len(attempts) == 1 else second

    monkeypatch.setattr(streams, "_DirectConnect", connect)
    connected_count = 0

    async def status(value):
        nonlocal connected_count
        if value == "CONNECTED":
            connected_count += 1
            if connected_count == 2:
                connected_twice.set()

    task = asyncio.create_task(stream.run(noop, status, noop))
    try:
        await asyncio.wait_for(connected_twice.wait(), 2)
        assert len(attempts) == 2
    finally:
        await stop(task)
    assert second.aborted


async def test_shutdown_with_full_status_queue_releases_socket_and_slot(clients, monkeypatch):
    make, _ = clients
    client = make()
    stream = make_stream(client)
    ws = FakeSocket(stream.topics)
    install_socket(monkeypatch, ws)
    monkeypatch.setattr(streams, "SHUTDOWN_NOTICE_TIMEOUT", .01)
    connected, blocked = asyncio.Event(), asyncio.Event()

    async def status(value):
        if value == "CONNECTED":
            connected.set()
        elif value == "DISCONNECTED":
            blocked.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(stream.run(noop, status, noop))
    await asyncio.wait_for(connected.wait(), 1)
    await stop(task)
    assert blocked.is_set() and ws.aborted
    with client._coordinated_http.coordinator.stream_slot():
        pass


@pytest.mark.parametrize("failure", ["auth_timeout", "cache_io"])
@pytest.mark.parametrize("priority", ["foreground", "background"])
async def test_auth_ambiguity_or_storage_error_never_retries(clients, monkeypatch, failure, priority):
    make, _ = clients
    issued = []

    async def handler(request):
        issued.append(request)
        if failure == "auth_timeout":
            await asyncio.Event().wait()
        return httpx.Response(200, json={"access_token": "fake", "expires_in": 3600})

    client = make(handler, timeout=.03, priority=priority)
    coordinator = client._coordinated_http.coordinator
    if failure == "cache_io":
        original = coordinator._write

        def bad_write(suffix, value):
            if suffix == "token.json":
                raise OSError("private path")
            return original(suffix, value)

        monkeypatch.setattr(coordinator, "_write", bad_write)

    async def forbidden(*args, **kwargs):
        pytest.fail("Must fail before WS")

    monkeypatch.setattr(streams, "_DirectConnect", forbidden)
    code = "BROKER_AUTH_OUTCOME_UNKNOWN" if failure == "auth_timeout" else "WS_COORDINATION_IO_FAILED"
    with pytest.raises(CoordinationError, match=code):
        await asyncio.wait_for(make_stream(client).run(noop, noop, noop), 1)
    assert len(issued) == 1


async def test_other_handshake_errors_do_not_expose_response_headers(clients, monkeypatch):
    make, _ = clients
    client = make()

    async def bad(*args, **kwargs):
        raise InvalidHeader("private-header", "secret-value")

    monkeypatch.setattr(streams, "_DirectConnect", bad)
    with pytest.raises(CoordinationError, match="WS_HANDSHAKE_INVALID") as raised:
        await make_stream(client).run(noop, noop, noop)
    assert "secret" not in str(raised.value)


def test_redirects_never_follow_an_alternate_destination():
    request = streams._DirectConnect(streams.URL, proxy=None)
    response = Response(302, "Found", Headers({"Location": "wss://example.invalid/"}))
    result = request.process_redirect(InvalidStatus(response))
    assert isinstance(result, CoordinationError)
    assert str(result) == "WS_REDIRECT_NOT_ALLOWED"


async def test_slot_exclusion_works_in_another_process_and_after_release(clients):
    make, _ = clients
    client = make()
    coordinator = client._coordinated_http.coordinator
    script = """
import sys
from backend.app.broker_coordination import BrokerCoordinator, CoordinationError, credential_fingerprint
async def issue(): raise AssertionError("No auth")
with BrokerCoordinator(sys.argv[1], fingerprint=credential_fingerprint("other", "key"),
        boot_id="fake-boot", issuer=issue, group_intervals={"AUTH": 0}, global_interval=0) as c:
    try:
        with c.stream_slot(): pass
    except CoordinationError as e:
        assert str(e)=="COORDINATED_STREAM_ALREADY_RUNNING"
        sys.exit(7)
"""
    with coordinator.stream_slot():
        result = subprocess.run([sys.executable, "-B", "-c", script, str(coordinator.root)],
                                capture_output=True, timeout=5)
        assert result.returncode == 7, result.stderr
    result = subprocess.run([sys.executable, "-B", "-c", script, str(coordinator.root)],
                            capture_output=True, timeout=5)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("adapter,action", [
    (ManualBroker, "submit"), (ManualBroker, "cancel"),
    (USManualBroker, "submit"), (USManualBroker, "cancel"),
])
async def test_manual_writers_without_service_guard_reject_before_token_or_http(adapter, action):
    token = AsyncMock(side_effect=AssertionError("No independent auth"))
    client = SimpleNamespace(_coordinated_http=object(), token=token)
    controls = dict(enabled=True, max_order_krw=1_000_000, max_order_usd=500)
    obj = adapter(controls, settings=Settings(_env_file=None))
    obj.client = client
    payload = dict(clientOrderId="manual-" + "a" * 24,
                   symbol="005930" if adapter is ManualBroker else "AAPL",
                   side="BUY", orderType="LIMIT", timeInForce="DAY", quantity="1",
                   price="10000" if adapter is ManualBroker else "100")
    if action == "cancel":
        payload = "owned"
    with pytest.raises(OrderRejected, match="MANUAL_DISPATCH_GUARD_REQUIRED"):
        await getattr(obj, action)(payload)
    token.assert_not_awaited()


async def test_cancel_during_handshake_releases_token_and_stream_locks(clients, monkeypatch):
    make, requests = clients
    client, other = make(), make()
    entered, aborted = asyncio.Event(), asyncio.Event()

    async def connect(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            # The installed websockets connect coroutine aborts its transport
            # on cancellation; this fake models that connector contract.
            aborted.set()

    monkeypatch.setattr(streams, "_DirectConnect", connect)
    task = asyncio.create_task(make_stream(client).run(noop, noop, noop))
    await asyncio.wait_for(entered.wait(), 1)
    await stop(task)
    assert aborted.is_set()
    assert await other.prices() == {"ok": True}
    assert sum(r.url.path == "/oauth2/token" for r in requests) == 1
    with other._coordinated_http.coordinator.stream_slot():
        pass


async def test_hanging_close_does_not_hide_invalid_ack_or_keep_slot(clients, monkeypatch):
    make, _ = clients
    client = make()
    stream = make_stream(client)
    ws = FakeSocket(stream.topics, ack={"type": "subscriptions", "subscribed": [], "rejected": []})
    monkeypatch.setattr(streams, "CLOSE_TIMEOUT", .01)

    async def hanging_close():
        await asyncio.Event().wait()

    ws.close = hanging_close
    calls = install_socket(monkeypatch, ws)
    with pytest.raises(CoordinationError, match="WS_SUBSCRIPTION_NOT_CONFIRMED"):
        await asyncio.wait_for(stream.run(noop, noop, noop), .5)
    assert len(calls) == 1 and ws.aborted
    with client._coordinated_http.coordinator.stream_slot():
        pass


@pytest.mark.parametrize("kind", ["false", "raises", "awaitable"])
async def test_initial_transport_gate_rejects_before_oauth(clients, kind):
    make, requests = clients
    client = make()

    async def result():
        return True

    def gate():
        if kind == "raises":
            raise RuntimeError("private gate")
        return result() if kind == "awaitable" else False

    with pytest.raises(CoordinationError, match="PRE_DISPATCH"):
        await client.http.post("/api/v1/orders", json={}, extensions={"broker_before_send": gate})
    assert requests == []


async def test_simultaneous_fatal_receive_and_keepalive_timeout_never_reconnects(clients, monkeypatch):
    make, _ = clients
    stream = make_stream(make())
    ws = FakeSocket(stream.topics)

    async def fatal(*args):
        raise CoordinationError("WS_CALLBACK_FAILED")

    async def transient(*args):
        raise TimeoutError

    monkeypatch.setattr(stream, "_consume", fatal)
    monkeypatch.setattr(stream, "_keepalive", transient)
    for _ in range(20):
        with pytest.raises(CoordinationError, match="WS_CALLBACK_FAILED"):
            await stream.session(ws, noop, noop, noop)
