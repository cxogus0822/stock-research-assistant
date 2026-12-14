"""Real local guardian IPC on ephemeral ports; all broker HTTP is mocked."""

import asyncio
import socket
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

import backend.app.broker_guard as guard_module
import backend.app.broker_http as http_module
import backend.app.broker_runtime as runtime_module
from backend.app.broker_coordination import credential_fingerprint
from backend.app.config import Settings
from backend.app.toss import BrokerError


@pytest.fixture
def guard_case(tmp_path, monkeypatch):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as temporary:
        temporary.bind(("127.0.0.1", 0))
        address = temporary.getsockname()
    assert address[1] != 18764
    monkeypatch.setattr(guard_module, "LEGACY_ADDRESS", address)
    monkeypatch.setattr(http_module, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(http_module, "GROUP_INTERVALS", dict.fromkeys(http_module.GROUP_INTERVALS, 0))
    original_transport = http_module.BrokerHTTP._transport

    def mock_only(self):
        assert isinstance(self._raw, httpx.MockTransport), "Real broker transport is forbidden"
        return original_transport(self)

    monkeypatch.setattr(http_module.BrokerHTTP, "_transport", mock_only)
    config = Settings(_env_file=None, data_source="toss", toss_client_id="synthetic-client",
                      toss_client_secret="synthetic-secret", toss_account_seq="synthetic-account")
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/oauth2/token":
            assert request.method == "POST"
            return httpx.Response(200, json={"access_token": "synthetic-token", "expires_in": 3600})
        assert request.method == "GET" and request.url.path == "/api/v1/accounts"
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        return httpx.Response(200, json={"result": []})

    return SimpleNamespace(
        root=tmp_path / "shared", config=config, address=address, requests=requests,
        fingerprint=credential_fingerprint("synthetic-client", "synthetic-secret"),
        transport=lambda: httpx.MockTransport(handler),
    )


@asynccontextmanager
async def serving_guardian(case):
    guardian = guard_module.BrokerGuardian(
        case.root, fingerprint=case.fingerprint, policy=http_module.shared_policy_identity(),
    )
    guardian.__enter__()
    stopped = threading.Event()

    def serve():
        while not stopped.is_set():
            guardian.serve_once(timeout=.01)

    task = asyncio.create_task(asyncio.to_thread(serve))

    async def close():
        stopped.set()
        try:
            await asyncio.wait_for(asyncio.shield(task), 2)
        finally:
            guardian.close()

    try:
        yield SimpleNamespace(guardian=guardian, close=close)
    finally:
        await close()


def assert_port_busy(address):
    assert address[1] != 18764
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competitor:
        with pytest.raises(OSError):
            competitor.bind(address)


def assert_port_available(address):
    assert address[1] != 18764
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competitor:
        competitor.bind(address)


@pytest.mark.asyncio
async def test_guardian_runtimes_share_cached_authentication(guard_case):
    case = guard_case
    async with serving_guardian(case):
        async with runtime_module.BrokerRuntime(case.root, case.config, guardian=True) as first:
            async with runtime_module.BrokerRuntime(case.root, case.config, guardian=True) as second:
                assert first._lock._socket.fileno() != second._lock._socket.fileno()
                assert_port_busy(case.address)
                async with first.session(case.config, transport=case.transport()) as first_client:
                    async with second.session(case.config, transport=case.transport()) as second_client:
                        assert await asyncio.gather(first_client.accounts(), second_client.accounts()) == [[], []]
                        assert first_client._coordinated_http.coordinator.policy == second_client._coordinated_http.coordinator.policy
                assert first_client.http.is_closed and second_client.http.is_closed
                assert sum(request.url.path == "/oauth2/token" for request in case.requests) == 1
                assert sum(request.url.path == "/api/v1/accounts" for request in case.requests) == 2
                assert_port_busy(case.address)
            assert_port_busy(case.address)
    assert_port_available(case.address)


@pytest.mark.asyncio
async def test_guardian_close_preserves_live_lease_and_existing_runtime(guard_case):
    case = guard_case
    async with serving_guardian(case) as server:
        async with runtime_module.BrokerRuntime(case.root, case.config, guardian=True) as runtime:
            async with runtime.session(case.config, transport=case.transport()) as client:
                assert await client.accounts() == []
                await server.close()
                assert not (case.root / guard_module.SOCKET_NAME).exists()
                assert_port_busy(case.address)
                before_join = len(case.requests)
                newcomer = runtime_module.BrokerRuntime(case.root, case.config, guardian=True)
                with pytest.raises(BrokerError, match="GUARD"):
                    async with newcomer:
                        pytest.fail("A new participant joined a closed guardian")
                assert newcomer._lock is None
                assert len(case.requests) == before_join
                # Local session/coordinator work remains protected by the received FD.
                assert await client.accounts() == []
            assert client.http.is_closed
            assert_port_busy(case.address)
        assert_port_available(case.address)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["root_removed", "root_replaced", "policy_changed"])
async def test_post_lease_binding_drift_closes_lease_before_client_or_cache_creation(
        guard_case, monkeypatch, change):
    case = guard_case
    acquire = guard_module.acquire_lease
    leases, sentinels = [], []
    original_http = runtime_module.BrokerHTTP

    class ObservedHTTP(original_http):
        def __init__(self, *args, **kwargs):
            sentinels.append(True)
            super().__init__(*args, **kwargs)

    async def receive_then_change(*args, **kwargs):
        lease = await acquire(*args, **kwargs)
        leases.append(lease)
        if change in {"root_removed", "root_replaced"}:
            case.root.rename(case.root.with_name("original-shared"))
            if change == "root_replaced":
                case.root.mkdir(mode=0o700)
        else:
            monkeypatch.setattr(http_module, "REFRESH_MARGIN", http_module.REFRESH_MARGIN + 1)
        return lease

    async with serving_guardian(case):
        monkeypatch.setattr(guard_module, "acquire_lease", receive_then_change)
        monkeypatch.setattr(runtime_module, "BrokerHTTP", ObservedHTTP)
        runtime = runtime_module.BrokerRuntime(case.root, case.config, guardian=True)
        with pytest.raises(BrokerError, match="BINDING_CHANGED|POLICY_CHANGED"):
            async with runtime:
                pytest.fail("A changed lease identity reached an open runtime")
        assert len(leases) == 1
        assert leases[0]._socket.fileno() == -1
        assert sentinels == []
        assert case.requests == []
        if change == "root_removed":
            assert not case.root.exists(), "A rejected join must not recreate a removed coordination root"
        elif change == "root_replaced":
            assert list(case.root.iterdir()) == []
        assert_port_busy(case.address)
    assert_port_available(case.address)


@pytest.mark.asyncio
async def test_guardian_policy_disagreement_denies_join_without_client_or_auth(guard_case, monkeypatch):
    case = guard_case
    async with serving_guardian(case):
        monkeypatch.setattr(http_module, "REFRESH_MARGIN", http_module.REFRESH_MARGIN + 1)
        runtime = runtime_module.BrokerRuntime(case.root, case.config, guardian=True)
        with pytest.raises(BrokerError, match="GUARD"):
            async with runtime:
                pytest.fail("An incompatible policy joined the guardian")
        assert runtime._lock is None
        assert runtime._sentinel is None
        assert case.requests == []
        assert_port_busy(case.address)
    assert_port_available(case.address)


def test_legacy_owner_blocks_guardian_before_root_creation(guard_case):
    case = guard_case
    assert not case.root.exists()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as legacy:
        legacy.bind(case.address)
        guardian = guard_module.BrokerGuardian(
            case.root, fingerprint=case.fingerprint, policy=http_module.shared_policy_identity(),
        )
        with pytest.raises(OSError):
            with guardian:
                pytest.fail("Guardian acquired ownership while legacy held the port")
        assert not case.root.exists()
        assert guardian._bound is None and guardian._listener is None and guardian._root_fd is None
        assert case.requests == []
    assert_port_available(case.address)

