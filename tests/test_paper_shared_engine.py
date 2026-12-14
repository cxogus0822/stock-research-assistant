"""PAPER engine injection tests: fake ownership sockets and broker HTTP only."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

import backend.app.broker_http as http_module
import backend.app.broker_runtime as runtime_module
import backend.app.broker_stream as stream_module
import backend.app.toss as toss_module
from backend.app.broker_coordination import CoordinationError
from backend.app.config import Settings
from backend.app.engine import TradingEngine
from backend.app.live_broker import TossExecution, WriteRejected
from backend.app.paper_broker_transport import PaperBrokerTransport, PaperOnlyLive
from backend.app.storage import Store
from backend.app.toss import BrokerError, TossClient, TossStream


@pytest.fixture
def shared_paper(tmp_path, monkeypatch):
    ports, requests = [], []

    class FakePort:
        def __init__(self):
            self.bound, self.closed = None, False
            ports.append(self)

        def bind(self, address):
            assert not any(port.bound == address and not port.closed for port in ports if port is not self)
            self.bound = address

        def getsockname(self):
            if self.closed:
                raise OSError("fake ownership lease closed")
            return self.bound

        def close(self):
            self.closed = True

    monkeypatch.setattr(runtime_module, "socket", SimpleNamespace(socket=FakePort))
    monkeypatch.setattr(runtime_module, "_boot_id", lambda: "11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(http_module, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(http_module, "GROUP_INTERVALS", dict.fromkeys(http_module.GROUP_INTERVALS, 0))
    original_transport = http_module.BrokerHTTP._transport

    def mock_only(self):
        raw = self._raw
        while isinstance(raw, PaperBrokerTransport):
            raw = raw.transport
        assert isinstance(raw, httpx.MockTransport), "Real broker network is forbidden"
        return original_transport(self)

    monkeypatch.setattr(http_module.BrokerHTTP, "_transport", mock_only)
    config = Settings(_env_file=None, data_source="toss", toss_client_id="synthetic-client",
                      toss_client_secret="synthetic-secret", toss_account_seq="synthetic-account")

    def handler(request):
        requests.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "synthetic-token", "expires_in": 3600})
        assert request.method == "GET", "A PAPER client dispatched a real order request to raw transport"
        assert request.url.path == "/api/v1/accounts"
        return httpx.Response(200, json={"result": []})

    @asynccontextmanager
    async def session(*, protected=True, read_only=True):
        async with runtime_module.BrokerRuntime(tmp_path / "shared", config) as runtime:
            raw = httpx.MockTransport(handler)
            transport = PaperBrokerTransport(raw) if protected else raw
            async with runtime.session(
                    config, priority="background", read_only=read_only, transport=transport) as client:
                yield SimpleNamespace(config=config, runtime=runtime, client=client,
                                      requests=requests, ports=ports, handler=handler)

    yield session
    assert all(port.closed for port in ports)


class UntouchedStore:
    def __getattribute__(self, name):
        pytest.fail("Invalid broker injection accessed Store before rejection: " + name)


@pytest.mark.asyncio
async def test_paper_engine_reuses_exact_borrowed_client_without_constructing_another(shared_paper, monkeypatch):
    async with shared_paper() as case:
        assert case.client._coordinated_http.policy.priority == "background"
        assert case.client._coordinated_http.policy.read_only is True
        store = Store("sqlite:///:memory:")
        try:
            def forbidden_init(*args, **kwargs):
                pytest.fail("Borrowed client injection constructed an additional TossClient")

            monkeypatch.setattr(TossClient, "__init__", forbidden_init)
            engine = TradingEngine(case.config, store, paper_only=True, broker_client=case.client)
            assert engine.client is case.client
            assert engine.client.http._transport is case.client._coordinated_http
            assert type(case.client._coordinated_http._raw) is PaperBrokerTransport
            assert isinstance(engine.live, PaperOnlyLive)
            assert not hasattr(engine.live, "executor")
            assert engine.live.s["armed"] is False
            assert engine.s["running"] is False and engine.s["paused"] is True
            assert case.requests == []
            assert not case.client.http.is_closed
            assert await engine.client.accounts() == []
            assert [request.url.path for request in case.requests] == ["/oauth2/token", "/api/v1/accounts"]
        finally:
            store.engine.dispose()
    assert case.client.http.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "non_paper", "demo", "dual_transport", "mismatched_config", "closed_client", "closed_shared",
    "unprotected", "uncoordinated", "foreign_object", "outer_transport", "mount", "auth", "redirect", "hook",
    "read_write_policy", "closed_paper_transport", "closed_coordinator", "dry_run_false", "truthy_paper_only",
])
async def test_invalid_paper_injection_is_rejected_before_store_access(shared_paper, change):
    async with shared_paper(
            protected=change != "unprotected", read_only=change != "read_write_policy") as case:
        config, client = case.config, case.client
        options = {"paper_only": True, "broker_client": client}
        legacy = None
        if change == "non_paper":
            options["paper_only"] = False
        elif change == "truthy_paper_only":
            options["paper_only"] = 1
        elif change == "dry_run_false":
            config.dry_run = False
        elif change == "demo":
            config = config.model_copy(update={"data_source": "demo"})
        elif change == "dual_transport":
            options["broker_transport"] = httpx.MockTransport(case.handler)
        elif change == "mismatched_config":
            config = config.model_copy(update={"toss_account_seq": "different-synthetic-account"})
        elif change == "closed_client":
            await client.close()
        elif change == "closed_shared":
            await client._coordinated_http.aclose()
        elif change == "closed_paper_transport":
            await client._coordinated_http._raw.aclose()
        elif change == "closed_coordinator":
            client._coordinated_http.coordinator.close()
        elif change == "uncoordinated":
            legacy = TossClient(config, transport=PaperBrokerTransport(httpx.MockTransport(case.handler)))
            options["broker_client"] = legacy
        elif change == "foreign_object":
            options["broker_client"] = SimpleNamespace(c=config, http=client.http,
                                                       _coordinated_http=client._coordinated_http)
        elif change == "outer_transport":
            client.http._transport = httpx.MockTransport(case.handler)
        elif change == "mount":
            client.http._mounts[object()] = httpx.MockTransport(case.handler)
        elif change == "auth":
            client.http.auth = httpx.BasicAuth("synthetic", "synthetic")
        elif change == "redirect":
            client.http.follow_redirects = True
        elif change == "hook":
            client.http.event_hooks["request"].append(lambda request: None)
        try:
            with pytest.raises((ValueError, BrokerError)):
                TradingEngine(config, UntouchedStore(), **options)
            assert case.requests == []
        finally:
            if legacy is not None:
                await legacy.close()
            if "broker_transport" in options:
                await options["broker_transport"].aclose()


@pytest.mark.parametrize("read_only", [0, 1, "true", None])
def test_read_only_capability_rejects_non_bool_values_before_io(tmp_path, read_only):
    root = tmp_path / "must-not-exist"
    with pytest.raises(CoordinationError, match="^INVALID_HTTP_COORDINATION_POLICY$"):
        http_module.HTTPPolicy(root, "synthetic-boot", read_only=read_only)
    assert not root.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("warm_token", [False, True], ids=["cold-token", "warm-token"])
async def test_unguarded_order_post_cannot_authenticate_or_mark_dispatched(shared_paper, warm_token):
    async with shared_paper() as case:
        store = Store("sqlite:///:memory:")
        try:
            engine = TradingEngine(case.config, store, paper_only=True, broker_client=case.client)
            if warm_token:
                assert await engine.client.accounts() == []
                assert [request.url.path for request in case.requests] == ["/oauth2/token", "/api/v1/accounts"]
            previous = list(case.requests)
            request = engine.client.http.build_request("POST", "/api/v1/orders", json={})
            with pytest.raises(CoordinationError, match="^PAPER_BROKER_WRITE_BLOCKED$"):
                await engine.client.http.send(request)
            assert "broker_dispatched" not in request.extensions
            assert "broker_token_generation" not in request.extensions
            assert case.requests == previous
        finally:
            store.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["submit", "cancel"])
@pytest.mark.parametrize("warm_token", [False, True], ids=["cold-token", "warm-token"])
async def test_even_authorized_live_adapter_cannot_dispatch_paper_order(shared_paper, action, warm_token):
    async with shared_paper() as case:
        store = Store("sqlite:///:memory:")
        try:
            engine = TradingEngine(case.config, store, paper_only=True, broker_client=case.client)
            if warm_token:
                assert await engine.client.accounts() == []
                assert [request.url.path for request in case.requests] == ["/oauth2/token", "/api/v1/accounts"]
            previous = list(case.requests)
            execution = TossExecution(engine.client, lambda intent, operation: True)
            with pytest.raises(WriteRejected, match="^PAPER_BROKER_WRITE_BLOCKED$"):
                if action == "submit":
                    await execution.submit(dict(symbol="SOXL", side="BUY", quantity=1,
                                                limit_price=42, client_order_id="synthetic-paper-order"))
                else:
                    await execution.cancel(dict(broker_order_id="synthetic-owned-order"))
            # The explicit read-only capability must reject even a valid gate before auth.
            assert case.requests == previous
            assert engine.live.s["armed"] is False
        finally:
            store.engine.dispose()


@pytest.mark.asyncio
async def test_borrowed_paper_client_selects_shared_websocket_branch(shared_paper, monkeypatch):
    async with shared_paper() as case:
        store = Store("sqlite:///:memory:")
        seen = []

        async def on_message(value):
            seen.append(("message", value))

        async def on_status(value):
            seen.append(("status", value))

        async def reconcile():
            seen.append(("reconcile", None))

        class FakeSharedStream:
            def __init__(self, client, declaration):
                assert client is case.client
                assert declaration[0] == {"type": "trade:us", "codes": list(case.config.symbols)}
                self.client = client

            async def run(self, message, status, sync):
                assert (message, status, sync) == (on_message, on_status, reconcile)
                await status("CONNECTED")
                await sync()
                return "SYNTHETIC_SHARED_STREAM"

        def forbidden_connect(*args, **kwargs):
            pytest.fail("Borrowed shared client selected the legacy websocket connector")

        monkeypatch.setattr(stream_module, "SharedStream", FakeSharedStream)
        monkeypatch.setattr(toss_module, "connect", forbidden_connect)
        try:
            engine = TradingEngine(case.config, store, paper_only=True, broker_client=case.client)
            result = await TossStream(engine.client).run(on_message, on_status, reconcile)
            assert result == "SYNTHETIC_SHARED_STREAM"
            assert seen == [("status", "CONNECTED"), ("reconcile", None)]
            assert case.requests == []
        finally:
            store.engine.dispose()
