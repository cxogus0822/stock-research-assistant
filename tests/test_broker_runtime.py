"""Runtime lifecycle regressions with fake sockets and HTTP only."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

import backend.app.broker_http as http_module
import backend.app.broker_runtime as module
from backend.app.toss import BrokerError

BOOT = "11111111-1111-4111-8111-111111111111"
ADDRESS = ("127.0.0.1", 18764)


@pytest.fixture
def config():
    return SimpleNamespace(
        toss_client_id=SecretStr("fake-id"),
        toss_client_secret=SecretStr("fake-secret"),
        toss_account_seq="", symbols=["SOXL"], dry_run=True, data_source="toss",
    )


@pytest.fixture
def fake_os(monkeypatch):
    held, events, sockets = {}, [], []

    class FakeSocket:
        def __init__(self):
            self.bound = None
            self.closed = False
            sockets.append(self)

        def setsockopt(self, *_args):
            pass

        def bind(self, address):
            if address in held:
                raise OSError("fake address busy")
            held[address] = self
            self.bound = address
            events.append("port-bound")

        def getsockname(self):
            if self.closed or self.bound is None:
                raise OSError("fake socket closed")
            return self.bound

        def close(self):
            if not self.closed and self.bound is not None:
                assert held[self.bound] is self
                del held[self.bound]
                events.append("port-closed")
            self.closed = True

    # Replace this module's reference, never socket.socket process-wide.
    monkeypatch.setattr(module, "socket", SimpleNamespace(socket=FakeSocket))
    monkeypatch.setattr(module, "_boot_id", lambda: BOOT)
    monkeypatch.setattr(http_module, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(http_module, "GROUP_INTERVALS", dict.fromkeys(http_module.GROUP_INTERVALS, 0))
    original_transport = http_module.BrokerHTTP._transport

    def mock_transport_only(self):
        assert self._raw is not None, "Test attempted a real HTTP transport"
        assert isinstance(self._raw, httpx.MockTransport)
        return original_transport(self)

    monkeypatch.setattr(http_module.BrokerHTTP, "_transport", mock_transport_only)
    return SimpleNamespace(held=held, events=events, sockets=sockets)


@pytest.fixture
def broker():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "fake-token", "expires_in": 3600})
        assert request.method == "GET"
        return httpx.Response(200, json={"result": {}})

    return SimpleNamespace(calls=calls, transport=lambda: httpx.MockTransport(handler))


async def dispose_test_runtime(runtime):
    """Test-only cleanup after asserting fail-closed behavior; socket is fake."""
    for client in list(runtime._sessions.values()):
        # Tests may deliberately replace client.close with a failing callback.
        await client.http.aclose()
    runtime._sessions.clear()
    await runtime.close()


@pytest.mark.asyncio
async def test_busy_runtime_touches_neither_credentials_nor_directory(tmp_path, fake_os):
    class PoisonConfig:
        @property
        def toss_client_id(self):
            pytest.fail("Credentials accessed before legacy exclusion")

    owner = module._legacy_lock()
    root = tmp_path / "never-created"
    runtime = module.BrokerRuntime(root, PoisonConfig())
    try:
        with pytest.raises(module.BrokerBusy):
            await runtime.__aenter__()
        assert not root.exists()
        assert fake_os.held[ADDRESS] is owner
    finally:
        owner.close()


@pytest.mark.asyncio
async def test_two_sessions_share_auth_and_keep_independent_markers(tmp_path, config, fake_os, broker):
    root = tmp_path / "shared"
    async with module.BrokerRuntime(root, config) as runtime:
        async with runtime.session(config, transport=broker.transport()) as first:
            assert len(list(root.glob("*.foreground-*"))) == 1
            async with runtime.session(config, transport=broker.transport()) as second:
                assert len(list(root.glob("*.foreground-*"))) == 2
                assert await first.token() == await second.token() == "fake-token"
            assert second.http.is_closed
            assert len(list(root.glob("*.foreground-*"))) == 1
        assert first.http.is_closed
        assert not list(root.glob("*.foreground-*"))
        assert ADDRESS in fake_os.held
    assert broker.calls == ["/oauth2/token"]
    assert ADDRESS not in fake_os.held


@pytest.mark.asyncio
async def test_background_session_has_no_lifetime_foreground_marker(tmp_path, config, fake_os, broker):
    root = tmp_path / "shared"
    async with module.BrokerRuntime(root, config) as runtime:
        async with runtime.session(config, priority="background", transport=broker.transport()) as client:
            assert not list(root.glob("*.foreground-*"))
            assert await client.token() == "fake-token"
            assert not list(root.glob("*.foreground-*"))
            assert ADDRESS in fake_os.held


@pytest.mark.asyncio
async def test_foreground_scope_blocks_background_between_requests(tmp_path, config, fake_os, broker):
    root, started = tmp_path / "shared", asyncio.Event()
    pending = None
    async with module.BrokerRuntime(root, config) as runtime:
        async def background():
            async with runtime.session(config, priority="background", transport=broker.transport()) as client:
                started.set()
                return await client.token()

        try:
            async with runtime.session(config, transport=broker.transport()) as front:
                assert await front.token() == "fake-token"
                pending = asyncio.create_task(background())
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.sleep(.04)
                assert not pending.done()
                assert broker.calls == ["/oauth2/token"]
            assert await asyncio.wait_for(pending, 1) == "fake-token"
        finally:
            if pending and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_with_active_session_keeps_barrier_and_refuses_new_sessions(tmp_path, config, fake_os, broker):
    runtime = await module.BrokerRuntime(tmp_path / "shared", config).__aenter__()
    try:
        async with runtime.session(config, transport=broker.transport()):
            with pytest.raises(BrokerError, match="SESSIONS_ACTIVE"):
                await runtime.close()
            assert ADDRESS in fake_os.held
            with pytest.raises(module.BrokerBusy):
                module._legacy_lock()
            with pytest.raises(BrokerError):
                async with runtime.session(config, transport=broker.transport()):
                    pytest.fail("Draining runtime admitted a new session")
        await runtime.close()
        assert ADDRESS not in fake_os.held
    finally:
        await dispose_test_runtime(runtime)


@pytest.mark.asyncio
async def test_foreground_timeout_cleans_marker_and_client_before_runtime_exit(tmp_path, config, fake_os, broker):
    root = tmp_path / "shared"
    async with module.BrokerRuntime(root, config) as runtime:
        with pytest.raises(BrokerError, match="COORDINATION_DEADLINE"):
            async with runtime.session(config, operation_timeout=.025, transport=broker.transport()) as client:
                await asyncio.Event().wait()
        assert client.http.is_closed
        assert not runtime._sessions
        assert not list(root.glob("*.foreground-*"))
        assert ADDRESS in fake_os.held


@pytest.mark.asyncio
async def test_session_cancellation_closes_only_its_marker(tmp_path, config, fake_os, broker):
    root = tmp_path / "shared"
    async with module.BrokerRuntime(root, config) as runtime:
        ready = [asyncio.Event(), asyncio.Event()]
        clients = []

        async def holder(index):
            async with runtime.session(config, transport=broker.transport()) as client:
                clients.append(client)
                ready[index].set()
                await asyncio.Event().wait()

        tasks = [asyncio.create_task(holder(i)) for i in range(2)]
        try:
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in ready)), 1)
            assert len(list(root.glob("*.foreground-*"))) == 2
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            assert len(list(root.glob("*.foreground-*"))) == 1
            assert len(runtime._sessions) == 1
            assert ADDRESS in fake_os.held
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert all(client.http.is_closed for client in clients)
        assert not runtime._sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["root_attribute", "root_inode", "root_missing", "boot", "pid", "credential"])
async def test_binding_changes_block_session_before_auth(tmp_path, config, fake_os, broker, monkeypatch, change):
    root = tmp_path / "shared"
    runtime = await module.BrokerRuntime(root, config).__aenter__()
    candidate = config
    try:
        if change == "root_attribute":
            runtime.root = tmp_path / "different"
        elif change in {"root_inode", "root_missing"}:
            root.rename(tmp_path / "previous-root")
            if change == "root_inode":
                root.mkdir(mode=0o700)
        elif change == "boot":
            monkeypatch.setattr(module, "_boot_id", lambda: "22222222-2222-4222-8222-222222222222")
        elif change == "pid":
            # Change this module's os reference, not the process-wide os module.
            real_os = module.os
            monkeypatch.setattr(module, "os", SimpleNamespace(
                getpid=lambda: runtime._pid + 1, fstat=real_os.fstat))
        else:
            candidate = SimpleNamespace(**vars(config))
            candidate.toss_client_secret = SecretStr("different-fake-secret")
        with pytest.raises(BrokerError, match="BROKER_RUNTIME_BINDING_CHANGED"):
            async with runtime.session(candidate, transport=broker.transport()):
                pytest.fail("Changed binding admitted a session")
        assert not broker.calls
        assert ADDRESS in fake_os.held
    finally:
        await dispose_test_runtime(runtime)


@pytest.mark.asyncio
async def test_failed_shared_client_close_retains_session_and_barrier(tmp_path, config, fake_os, broker):
    runtime = await module.BrokerRuntime(tmp_path / "shared", config).__aenter__()
    try:
        with pytest.raises(RuntimeError, match="fake close failure"):
            async with runtime.session(config, transport=broker.transport()) as client:
                async def fail_close():
                    raise RuntimeError("fake close failure")
                client.close = fail_close
        assert len(runtime._sessions) == 1
        with pytest.raises(BrokerError, match="SESSIONS_ACTIVE"):
            await runtime.close()
        assert ADDRESS in fake_os.held
        with pytest.raises(module.BrokerBusy):
            module._legacy_lock()
    finally:
        await dispose_test_runtime(runtime)


@pytest.mark.asyncio
async def test_cancellation_during_successful_cleanup_finishes_and_untracks_session(tmp_path, config, fake_os, broker):
    runtime = await module.BrokerRuntime(tmp_path / "shared", config).__aenter__()
    cleanup_started, cleanup_release = asyncio.Event(), asyncio.Event()
    clients = []

    async def worker():
        async with runtime.session(config, transport=broker.transport()) as client:
            clients.append(client)
            original_close = client.close
            async def delayed_close():
                cleanup_started.set()
                await cleanup_release.wait()
                await original_close()
            client.close = delayed_close

    task = asyncio.create_task(worker())
    try:
        await asyncio.wait_for(cleanup_started.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        assert ADDRESS in fake_os.held
        cleanup_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert clients[0].http.is_closed
        assert not runtime._sessions
        await runtime.close()
        assert ADDRESS not in fake_os.held
    finally:
        cleanup_release.set()
        await asyncio.gather(task, return_exceptions=True)
        await dispose_test_runtime(runtime)


@pytest.mark.asyncio
async def test_second_cancellation_cannot_release_barrier_with_cleanup_pending(tmp_path, config, fake_os, broker):
    runtime = await module.BrokerRuntime(tmp_path / "shared", config).__aenter__()
    cleanup_started, cleanup_release, cleanup_done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def worker():
        async with runtime.session(config, transport=broker.transport()) as client:
            original_close = client.close
            async def delayed_close():
                cleanup_started.set()
                await cleanup_release.wait()
                await original_close()
                cleanup_done.set()
            client.close = delayed_close

    task = asyncio.create_task(worker())
    try:
        await asyncio.wait_for(cleanup_started.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not cleanup_done.is_set()
        with pytest.raises(BrokerError, match="SESSIONS_ACTIVE"):
            await runtime.close()
        assert ADDRESS in fake_os.held
    finally:
        cleanup_release.set()
        await asyncio.wait_for(cleanup_done.wait(), 1)
        await asyncio.gather(task, return_exceptions=True)
        await dispose_test_runtime(runtime)


@pytest.mark.asyncio
async def test_legacy_closes_client_before_releasing_port(config, fake_os):
    class FakeClient:
        async def close(self):
            assert ADDRESS in fake_os.held
            fake_os.events.append("client-closed")

    async with module.broker_session(config, client_factory=lambda _: FakeClient()):
        assert ADDRESS in fake_os.held
    assert fake_os.events == ["port-bound", "client-closed", "port-closed"]


@pytest.mark.asyncio
async def test_legacy_close_failure_keeps_exclusion(config, fake_os):
    class FakeClient:
        async def close(self):
            raise RuntimeError("fake close failure")

    try:
        with pytest.raises(RuntimeError, match="fake close failure"):
            async with module.broker_session(config, client_factory=lambda _: FakeClient()):
                pass
        assert ADDRESS in fake_os.held
        with pytest.raises(module.BrokerBusy):
            module._legacy_lock()
    finally:
        # No real socket: release the deliberately quarantined test lock.
        for sock in fake_os.sockets:
            sock.close()


@pytest.mark.asyncio
async def test_failed_client_factory_releases_unused_legacy_lock(config, fake_os):
    def factory(_):
        raise RuntimeError("constructor failed")
    with pytest.raises(RuntimeError, match="constructor failed"):
        async with module.broker_session(config, client_factory=factory):
            pytest.fail("Constructor failure was ignored")
    assert ADDRESS not in fake_os.held


@pytest.mark.asyncio
async def test_runtime_is_one_shot_even_after_clean_close(tmp_path, config, fake_os):
    runtime = module.BrokerRuntime(tmp_path / "shared", config)
    async with runtime:
        assert ADDRESS in fake_os.held
    with pytest.raises(BrokerError, match="ALREADY_USED"):
        await runtime.__aenter__()
    assert ADDRESS not in fake_os.held


@pytest.mark.parametrize("change", ["transport", "mount", "auth", "redirect", "hook"])
async def test_miswired_factory_refuses_before_auth_and_closes_declared_transport(
        tmp_path, config, fake_os, broker, change):
    clients, original_http = [], []

    def factory(settings, **kwargs):
        client = module.TossClient(settings, transport=broker.transport(), **kwargs)
        clients.append(client)
        original_http.append(client.http)
        if change == "transport":
            client.http = httpx.AsyncClient(transport=broker.transport())
        elif change == "mount":
            client.http._mounts[object()] = broker.transport()
        elif change == "auth":
            client.http.auth = httpx.BasicAuth("fake", "fake")
        elif change == "redirect":
            client.http.follow_redirects = True
        else:
            client.http.event_hooks["request"].append(lambda _: None)
        return client

    try:
        async with module.BrokerRuntime(tmp_path / "shared", config) as runtime:
            with pytest.raises(BrokerError, match="CLIENT_NOT_COORDINATED"):
                async with runtime.session(config, client_factory=factory):
                    pytest.fail("Miswired client passed runtime validation")
            assert not runtime._sessions
            assert ADDRESS in fake_os.held
        assert broker.calls == []
        assert clients[0].http.is_closed
        assert clients[0]._coordinated_http._closed
    finally:
        for client in original_http:
            await client.aclose()
