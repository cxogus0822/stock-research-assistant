"""Durable PAPER lifecycle with a real coordinator and synthetic broker I/O."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

import backend.app.broker_http as http_module
import backend.app.broker_runtime as broker_module
import backend.app.paper_runtime as paper_module
from backend.app.engine import TradingEngine
from backend.app.paper_broker_transport import PaperBrokerTransport
from backend.app.toss import BrokerError
from tests.test_paper_runtime import initialized as initialized
from tests.test_paper_runtime import open_existing, runtime_record


@pytest.fixture
def shared_case(initialized, tmp_path, monkeypatch):
    held, sockets, requests, closed = {}, [], [], []
    *_, path = initialized

    class FakePort:
        def __init__(self):
            self.address = None
            self.closed = False
            sockets.append(self)

        def setsockopt(self, *_):
            pass

        def bind(self, address):
            if address in held:
                raise OSError("Synthetic ownership conflict")
            self.address = address
            held[address] = self

        def getsockname(self):
            if self.closed or self.address is None:
                raise OSError("Synthetic socket closed")
            return self.address

        def close(self):
            if not self.closed and self.address is not None:
                assert held.pop(self.address) is self
            self.closed = True

    monkeypatch.setattr(broker_module, "socket", SimpleNamespace(socket=FakePort))
    monkeypatch.setattr(http_module, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(http_module, "GROUP_INTERVALS", dict.fromkeys(http_module.GROUP_INTERVALS, 0))
    native_transport = http_module.BrokerHTTP._transport

    def mock_paper_only(self):
        assert type(self._raw) is PaperBrokerTransport
        assert isinstance(self._raw.transport, httpx.MockTransport), "No real broker I/O allowed"
        return native_transport(self)

    monkeypatch.setattr(http_module.BrokerHTTP, "_transport", mock_paper_only)

    def handler(request):
        requests.append(request)
        if request.url.path == "/oauth2/token":
            assert request.method == "POST"
            return httpx.Response(200, json={"access_token": "synthetic-token", "expires_in": 3600})
        assert request.method == "GET" and request.url.path == "/api/v1/accounts"
        return httpx.Response(200, json={"result": []})

    class ObservedTransport(httpx.MockTransport):
        def __init__(self, *, close_hook=None):
            super().__init__(handler)
            self.close_hook = close_hook
            self.close_calls = 0

        async def aclose(self):
            self.close_calls += 1
            closed.append(runtime_record(path)["phase"])
            if self.close_hook is not None:
                await self.close_hook()
            await super().aclose()

    return SimpleNamespace(root=tmp_path / "shared-broker", held=held, sockets=sockets,
                           requests=requests, closed=closed, transport=ObservedTransport)


class SharedStoppedEngine(TradingEngine):
    async def run(self):
        assert self.client._coordinated_http.policy.priority == "background"
        assert self.db.records("paper_runtime")[0]["phase"] == "ACTIVE"
        assert await self.client.accounts() == []
        self.s.update(worker_status="STOPPED", running=False, paused=False,
                      ws_status="DISCONNECTED", reconciled=False)
        self.persist()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["runtime", "orphan_transport"])
async def test_invalid_shared_options_leave_clean_ledger_and_never_fall_back(
        initialized, shared_case, invalid):
    *_, path = initialized
    before = runtime_record(path)
    options = ({"broker_runtime": object()} if invalid == "runtime"
               else {"broker_transport": object()})

    def forbidden_factory(*args, **kwargs):
        pytest.fail("Invalid shared options reached a legacy engine factory")

    with open_existing(initialized) as session:
        with pytest.raises(paper_module.PaperRuntimeError, match="PAPER_BROKER_RUNTIME_REQUIRED"):
            await session.run(forbidden_factory, **options)
        assert session._used is False
        assert runtime_record(path) == before
        assert not (path.parent / "boots").exists()
        assert shared_case.requests == [] and shared_case.sockets == []


@pytest.mark.asyncio
async def test_shared_clean_after_transport_close_and_session_exit_twice(initialized, shared_case):
    case = shared_case
    clients, transports = [], []
    _, _, credentials, _, profile, path = initialized

    def factory(*args, **kwargs):
        engine = SharedStoppedEngine(*args, **kwargs)
        clients.append(engine.client)
        return engine

    async with broker_module.BrokerRuntime(case.root, credentials) as runtime:
        for _ in range(2):
            transport = case.transport()
            transports.append(transport)
            with open_existing(initialized) as session:
                original_save = session.store.save

                def save(state, *args, **kwargs):
                    if state.get("paper_runtime", {}).get("phase") == "CLEAN":
                        assert not runtime._sessions
                        assert clients[-1].http.is_closed
                        assert transport.close_calls == 1
                    return original_save(state, *args, **kwargs)

                session.store.save = save
                await session.run(factory, broker_runtime=runtime, broker_transport=transport)
                assert runtime_record(path)["phase"] == "CLEAN"
                assert not runtime._sessions
                assert not list(case.root.glob("*.foreground-*"))
                assert case.held
        assert len(case.requests) == 3  # One synthetic auth, two reads across restarts.
        assert case.closed == ["ACTIVE", "ACTIVE"]
        assert clients[0] is not clients[1]
        assert all(client.http.is_closed for client in clients)
        state = paper_module.read_existing_ledger(path, profile)
        assert state["cash"] == 739.12 and state["orders"] == []
        assert state["running"] is False and state["paused"] is True
    assert case.held == {}


@pytest.mark.asyncio
async def test_constructor_failure_closes_borrowed_client_and_latches_fatal(initialized, shared_case):
    case = shared_case
    _, _, credentials, _, _, path = initialized
    borrowed = []

    def fail_factory(*args, **kwargs):
        borrowed.append(kwargs["broker_client"])
        assert runtime_record(path)["phase"] == "ACTIVE"
        raise RuntimeError("Synthetic private exception must not be persisted")

    async with broker_module.BrokerRuntime(case.root, credentials) as runtime:
        with open_existing(initialized) as session:
            with pytest.raises(paper_module.PaperRuntimeError, match="PAPER_WORKER_FAILED"):
                await session.run(fail_factory, broker_runtime=runtime, broker_transport=case.transport())
            assert borrowed[0].http.is_closed
            assert not runtime._sessions
            record = runtime_record(path)
            assert record["phase"] == "FATAL"
            assert "private" not in str(record)
            assert case.requests == []
        with pytest.raises(paper_module.PaperProfileError, match="FATAL_REQUIRES_REVIEW"):
            with open_existing(initialized):
                pytest.fail("Failed shared startup was restarted as clean")
    assert case.held == {}


@pytest.mark.asyncio
async def test_cancelled_shared_owner_releases_session_but_latches_fatal(initialized, shared_case):
    case = shared_case
    entered = asyncio.Event()
    _, _, credentials, _, profile, path = initialized
    borrowed = []

    class BlockingEngine(SharedStoppedEngine):
        async def run(self):
            borrowed.append(self.client)
            await self.client.accounts()
            self.s.update(worker_status="RUNNING")
            self.persist()
            entered.set()
            await asyncio.Event().wait()

    async with broker_module.BrokerRuntime(case.root, credentials) as runtime:
        async def owner():
            with open_existing(initialized) as session:
                await session.run(BlockingEngine, broker_runtime=runtime,
                                  broker_transport=case.transport())

        task = asyncio.create_task(owner())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            assert runtime._sessions
            assert not list(case.root.glob("*.foreground-*"))
            async with runtime.session(
                    credentials, transport=PaperBrokerTransport(case.transport())) as foreground:
                assert await foreground.accounts() == []
            assert not list(case.root.glob("*.foreground-*"))
            task.cancel()
            result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
            assert isinstance(result, asyncio.CancelledError)
            assert borrowed[0].http.is_closed
            assert not runtime._sessions
            assert runtime_record(path)["phase"] == "FATAL"
            assert paper_module.read_existing_ledger(path, profile)["cash"] == 739.12
            assert case.held
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert case.held == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["client", "borrowed_flag"])
async def test_factory_cannot_replace_owned_shared_client(initialized, shared_case, change):
    case = shared_case
    _, _, credentials, _, _, path = initialized
    borrowed = []

    class WrongClient(SharedStoppedEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            borrowed.append(self.client)
            if change == "client":
                self.client = None
            else:
                self._borrowed_client = False

        async def run(self):
            pytest.fail("A factory replaced the owned shared client")

    async with broker_module.BrokerRuntime(case.root, credentials) as runtime:
        with open_existing(initialized) as session:
            with pytest.raises(paper_module.PaperRuntimeError, match="PAPER_WORKER_FAILED"):
                await session.run(WrongClient, broker_runtime=runtime, broker_transport=case.transport())
            assert borrowed[0].http.is_closed
            assert not runtime._sessions
            assert runtime_record(path)["phase"] == "FATAL"
            assert case.requests == []
    assert case.held == {}


@pytest.mark.asyncio
async def test_failed_transport_close_keeps_broker_ownership_and_never_clean(initialized, shared_case):
    case = shared_case
    _, _, credentials, _, _, path = initialized

    async def bad_close():
        raise OSError("Synthetic private teardown failure")

    runtime = broker_module.BrokerRuntime(case.root, credentials)
    await runtime.__aenter__()
    transport = case.transport(close_hook=bad_close)
    try:
        with open_existing(initialized) as session:
            with pytest.raises(paper_module.PaperRuntimeError, match="PAPER_WORKER_FAILED"):
                await session.run(SharedStoppedEngine, broker_runtime=runtime,
                                  broker_transport=transport)
            assert runtime_record(path)["phase"] == "FATAL"
            assert runtime._sessions and case.held
            assert runtime._state == "DRAINING"
            assert transport.close_calls == 1
        with pytest.raises(BrokerError, match="SESSIONS_ACTIVE"):
            await runtime.close()
        assert case.held
    finally:
        # Test-only cleanup after asserting failed ownership, with no real socket.
        runtime._sessions.clear()
        await runtime.close()
    assert case.held == {}


@pytest.mark.asyncio
async def test_cancellation_waits_for_shared_close_before_fatal_and_keeps_port(initialized, shared_case):
    case = shared_case
    closing, release = asyncio.Event(), asyncio.Event()
    _, _, credentials, _, _, path = initialized

    async def delayed_close():
        closing.set()
        await release.wait()

    async with broker_module.BrokerRuntime(case.root, credentials) as runtime:
        transport = case.transport(close_hook=delayed_close)

        async def owner():
            with open_existing(initialized) as session:
                await session.run(SharedStoppedEngine, broker_runtime=runtime,
                                  broker_transport=transport)

        task = asyncio.create_task(owner())
        try:
            await asyncio.wait_for(closing.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert runtime_record(path)["phase"] == "ACTIVE"
            assert runtime._sessions and case.held
            release.set()
            result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
            assert isinstance(result, asyncio.CancelledError)
            assert runtime_record(path)["phase"] == "FATAL"
            assert not runtime._sessions and case.held
            assert transport.close_calls == 1
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert case.held == {}
