"""Local readiness tests: fake identities and optional ephemeral Unix IPC only."""
import asyncio
import socket
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from backend.app import broker_guard as guard
from scripts import broker_guard_ready as ready


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path / "coord"
    root.mkdir(mode=0o700)
    config = SimpleNamespace(dry_run=True, data_source="toss",
                            toss_client_id=SecretStr("synthetic-client"),
                            toss_client_secret=SecretStr("synthetic-secret"))
    monkeypatch.setattr(ready, "Settings", lambda: pytest.fail("No real settings allowed"))
    monkeypatch.setattr(ready, "RETRY_INTERVAL", .001)
    return SimpleNamespace(root=root, config=config)


def fake_lease(case, **changes):
    info = case.root.stat()
    fields = dict(directory=(info.st_dev, info.st_ino), boot_id=guard.kernel_boot_id(),
                  fingerprint=ready.credential_fingerprint("synthetic-client", "synthetic-secret"),
                  policy=ready.shared_policy_identity(), closed=False,
                  getsockname=lambda: guard.LEGACY_ADDRESS)
    fields.update(changes)
    lease = SimpleNamespace(**fields)
    def close():
        lease.closed = True
    lease.close = close
    return lease


@pytest.mark.parametrize("timeout", [0, -1, 31, True, float("nan"), float("inf"), "5"])
async def test_invalid_deadline_before_settings(case, timeout):
    with pytest.raises(guard.GuardError, match="INVALID_TIMEOUT"):
        await ready.wait_ready(case.root, timeout=timeout)


@pytest.mark.parametrize("root", ["relative", "", Path("/tmp/../unsafe"), None])
async def test_invalid_root_before_settings(case, root):
    with pytest.raises(guard.GuardError, match="INVALID_ROOT"):
        await ready.wait_ready(root)


@pytest.mark.parametrize("dry_run,data_source", [(False, "toss"), (1, "toss"), (True, "demo")])
async def test_configuration_mode_rejected_before_acquire(case, monkeypatch, dry_run, data_source):
    case.config.dry_run, case.config.data_source = dry_run, data_source
    acquire = AsyncMock()
    monkeypatch.setattr(guard, "acquire_lease", acquire)
    with pytest.raises(guard.GuardError, match="CONFIGURATION_REQUIRED"):
        await ready.wait_ready(case.root, config=case.config)
    acquire.assert_not_awaited()


async def test_success_checks_and_closes_lease_without_root_writes(case, monkeypatch):
    lease = fake_lease(case)
    acquire = AsyncMock(return_value=lease)
    monkeypatch.setattr(guard, "acquire_lease", acquire)
    await ready.wait_ready(case.root, config=case.config)
    assert lease.closed and list(case.root.iterdir()) == []
    acquire.assert_awaited_once_with(case.root, fingerprint=lease.fingerprint,
                                   policy=lease.policy, boot_id=lease.boot_id)


async def test_temporary_unavailability_retries_until_verified(case, monkeypatch):
    lease = fake_lease(case)
    acquire = AsyncMock(side_effect=[guard.GuardError("BROKER_GUARD_UNAVAILABLE"), lease])
    monkeypatch.setattr(guard, "acquire_lease", acquire)
    await ready.wait_ready(case.root, config=case.config)
    assert acquire.await_count == 2 and lease.closed


async def test_missing_root_is_waited_for_but_never_created(case, monkeypatch):
    case.root.rmdir()
    acquire = AsyncMock()
    monkeypatch.setattr(guard, "acquire_lease", acquire)
    with pytest.raises(guard.GuardError, match="READY_TIMEOUT"):
        await ready.wait_ready(case.root, timeout=.01, config=case.config)
    assert not case.root.exists()
    acquire.assert_not_awaited()


async def test_starting_guardian_can_create_root_during_bounded_wait(case, monkeypatch):
    lease = fake_lease(case)
    case.root.rmdir()
    async def create_root():
        await asyncio.sleep(.002)
        case.root.mkdir(mode=0o700)
        info = case.root.stat()
        lease.directory = (info.st_dev, info.st_ino)
    task = asyncio.create_task(create_root())
    monkeypatch.setattr(guard, "acquire_lease", AsyncMock(return_value=lease))
    await ready.wait_ready(case.root, timeout=.2, config=case.config)
    await task
    assert lease.closed


@pytest.mark.parametrize("code", ["BROKER_GUARD_IDENTITY_MISMATCH", "BROKER_GUARD_INVALID_PACKET",
                                  "BROKER_GUARD_INVALID_LEASE", "BROKER_GUARD_UNSAFE_ENDPOINT"])
async def test_protocol_rejection_is_not_retried(case, monkeypatch, code):
    acquire = AsyncMock(side_effect=guard.GuardError(code))
    monkeypatch.setattr(guard, "acquire_lease", acquire)
    with pytest.raises(guard.GuardError, match=code):
        await ready.wait_ready(case.root, config=case.config)
    acquire.assert_awaited_once()


@pytest.mark.parametrize("kind", ["public", "symlink", "file"])
async def test_unsafe_root_rejected_without_connecting(case, monkeypatch, kind):
    if kind == "public":
        case.root.chmod(0o755)
    else:
        case.root.rmdir()
        if kind == "symlink":
            case.root.symlink_to(case.root.parent)
        else:
            case.root.write_text("not a directory")
    acquire = AsyncMock()
    monkeypatch.setattr(guard, "acquire_lease", acquire)
    with pytest.raises(guard.GuardError, match="UNSAFE_DIRECTORY"):
        await ready.wait_ready(case.root, config=case.config)
    acquire.assert_not_awaited()


@pytest.mark.parametrize("field,value", [("directory", (0, 0)), ("boot_id", "other"),
                                       ("fingerprint", "0" * 64), ("policy", "0" * 64),
                                       ("getsockname", lambda: ("127.0.0.1", 1))])
async def test_failed_post_acquire_validation_still_closes(case, monkeypatch, field, value):
    lease = fake_lease(case, **{field: value})
    monkeypatch.setattr(guard, "acquire_lease", AsyncMock(return_value=lease))
    with pytest.raises(guard.GuardError, match="BINDING_CHANGED"):
        await ready.wait_ready(case.root, config=case.config)
    assert lease.closed


async def test_overall_timeout_cancels_and_awaits_pending_acquire_cleanup(case, monkeypatch):
    closed = []
    async def acquire(*_, **__):
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            closed.append(True)
    monkeypatch.setattr(guard, "acquire_lease", acquire)
    with pytest.raises(guard.GuardError, match="READY_TIMEOUT"):
        await ready.wait_ready(case.root, timeout=.01, config=case.config)
    assert closed == [True]


async def test_caller_cancellation_propagates_after_acquire_cleanup(case, monkeypatch):
    entered, closed = asyncio.Event(), []
    async def acquire(*_, **__):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    monkeypatch.setattr(guard, "acquire_lease", acquire)
    task = asyncio.create_task(ready.wait_ready(case.root, config=case.config))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [True]


@pytest.mark.parametrize("error,expected", [(None, "BROKER_GUARD_LOCAL_LEASE_READY"),
    (guard.GuardError("BROKER_GUARD_READY_TIMEOUT"), "BROKER_GUARD_READY_FAILED (BROKER_GUARD_READY_TIMEOUT)"),
    (guard.GuardError("untrusted secret data"), "BROKER_GUARD_READY_FAILED (GuardError)"),
    (OSError("credential/path/token detail"), "BROKER_GUARD_READY_FAILED (OSError)")])
def test_cli_prints_only_fixed_status(monkeypatch, capsys, tmp_path, error, expected):
    probe = AsyncMock(side_effect=error)
    monkeypatch.setattr(ready, "wait_ready", probe)
    monkeypatch.setattr(ready.broker_process, "run_cli", lambda operation: asyncio.run(operation()))
    monkeypatch.setattr(ready.logging, "disable", lambda *_: None)
    monkeypatch.setattr("sys.argv", ["ready", "--root", str(tmp_path), "--timeout", "2"])
    assert ready.main() == (0 if error is None else 1)
    assert capsys.readouterr().out.strip() == expected
    probe.assert_awaited_once_with(tmp_path, timeout=2.0)


async def test_real_local_descriptor_handoff_closes_without_auth_or_cache(case, monkeypatch):
    # No connection is made to this TCP address: it is only an ephemeral exclusion FD.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as temporary:
        temporary.bind(("127.0.0.1", 0))
        address = temporary.getsockname()
    assert address[1] != 18764
    monkeypatch.setattr(guard, "LEGACY_ADDRESS", address)
    from backend.app import broker_http
    monkeypatch.setattr(broker_http.BrokerHTTP, "__init__", lambda *_a, **_k: pytest.fail("No HTTP client allowed"))
    fp = ready.credential_fingerprint("synthetic-client", "synthetic-secret")
    guardian = guard.BrokerGuardian(case.root, fingerprint=fp, policy=ready.shared_policy_identity())
    stopped = threading.Event()
    errors = []
    with guardian:
        def serve():
            try:
                while not stopped.is_set():
                    guardian.serve_once(timeout=.01)
            except BaseException as exc:
                errors.append(type(exc).__name__)
        thread = threading.Thread(target=serve)
        thread.start()
        try:
            await ready.wait_ready(case.root, config=case.config)
            assert {p.name for p in case.root.iterdir()} == {guard.SOCKET_NAME}
        finally:
            stopped.set()
            await asyncio.to_thread(thread.join, 2)
            assert not thread.is_alive() and errors == []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(address)  # Readiness did not retain its duplicate lease.
    assert list(case.root.iterdir()) == []
