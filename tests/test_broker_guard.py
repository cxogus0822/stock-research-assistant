"""OS-level guardian tests: private Unix IPC and ephemeral TCP bind only.

Never binds the production 18764 port, authenticates, sends TCP traffic, or
changes services. Multiprocessing uses spawn to avoid inherited guard FDs.
"""
from __future__ import annotations

import array
import asyncio
import errno
import json
import multiprocessing
import os
import socket

import pytest

import backend.app.broker_guard as guard

FP, POLICY = "1" * 64, "2" * 64


def _unused_address():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        address = probe.getsockname()
    assert address[1] != 18764
    return address


@pytest.fixture
def address(monkeypatch):
    value = _unused_address()
    monkeypatch.setattr(guard, "LEGACY_ADDRESS", value)
    return value


def assert_port_blocked(address):
    assert address[1] != 18764
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        with pytest.raises(OSError) as caught:
            probe.bind(address)
        assert caught.value.errno == errno.EADDRINUSE


def assert_port_available(address):
    assert address[1] != 18764
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(address)


def _guardian_process(root, address, ready):
    import backend.app.broker_guard as child_guard
    assert address[1] != 18764
    child_guard.LEGACY_ADDRESS = address
    try:
        with child_guard.BrokerGuardian(root, fingerprint=FP, policy=POLICY) as service:
            ready.send(("ready", os.getpid()))
            while True:
                service.serve_once(timeout=.05)
    except BaseException as exc:
        # No raw exceptions, environment, credentials, or packet data.
        ready.send(("error", type(exc).__name__))
        raise
    finally:
        ready.close()


@pytest.mark.asyncio
async def test_guardian_death_cannot_release_two_independent_leases(tmp_path, address):
    root = tmp_path / "coord"
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_guardian_process, args=(str(root), address, send))
    leases = []
    process.start()
    send.close()
    try:
        assert receive.poll(5), "Guardian did not become ready"
        assert receive.recv() == ("ready", process.pid)
        for _ in range(2):
            leases.append(await guard.acquire_lease(
                root, fingerprint=FP, policy=POLICY, boot_id=guard.kernel_boot_id()))
        assert all(lease.guardian_pid == process.pid for lease in leases)
        assert leases[0]._socket.fileno() != leases[1]._socket.fileno()
        assert all(not os.get_inheritable(lease._socket.fileno()) for lease in leases)
        assert all(lease.getsockname() == address for lease in leases)
        process.kill()  # No guardian cleanup/finally: demonstrate kernel FD ownership.
        process.join(5)
        assert not process.is_alive()
        assert_port_blocked(address)
        leases.pop().close()
        assert_port_blocked(address)
        leases.pop().close()
        assert_port_available(address)
    finally:
        for lease in leases:
            lease.close()
        if process.is_alive():
            process.kill()
        process.join(5)
        receive.close()
        process.close()


def test_existing_endpoint_is_never_unlinked_by_failed_start(tmp_path, address):
    root = tmp_path / "coord"
    root.mkdir(mode=0o700)
    path = root / guard.SOCKET_NAME
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as stale:
        stale.bind(str(path))
    before = path.stat()
    with pytest.raises(OSError):
        with guard.BrokerGuardian(root, fingerprint=FP, policy=POLICY):
            pytest.fail("Guardian replaced an existing endpoint")
    after = path.stat()
    assert (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
    assert_port_available(address)


def test_close_preserves_a_replacement_endpoint(tmp_path, address):
    root = tmp_path / "coord"
    service = guard.BrokerGuardian(root, fingerprint=FP, policy=POLICY).__enter__()
    path = root / guard.SOCKET_NAME
    try:
        path.unlink()
        path.write_bytes(b"replacement-owner")
        service.close()
        assert path.read_bytes() == b"replacement-owner"
        assert_port_available(address)
    finally:
        service.close()


async def fake_reply(root, bound, mutation):
    """One fake same-UID guardian. Caller closes its original bound TCP FD."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    channel = None
    try:
        listener.bind(str(root / guard.SOCKET_NAME))
        os.chmod(root / guard.SOCKET_NAME, 0o600)
        listener.listen(1)
        listener.setblocking(False)
        loop = asyncio.get_running_loop()
        channel, _ = await loop.sock_accept(listener)
        channel.setblocking(False)
        request = json.loads(await loop.sock_recv(channel, guard.MAX_PACKET))
        response = {**request, "guardian_pid": os.getpid()}
        descriptor_count = 1
        if mutation == "nonce":
            response["nonce"] = ("0" if response["nonce"][0] != "0" else "1") + response["nonce"][1:]
        elif mutation == "pid":
            response["guardian_pid"] += 1
        elif mutation in {"fingerprint", "policy"}:
            response[mutation] = "3" * 64
        elif mutation == "boot":
            response["boot_id"] = "wrong-boot"
        elif mutation == "root":
            response["root"][1] += 1
        elif mutation == "extra":
            response["unexpected"] = True
        elif mutation == "bool_version":
            response["version"] = True
        elif mutation == "two_fds":
            descriptor_count = 2
        elif mutation == "zero_fds":
            descriptor_count = 0
        elif mutation == "truncated_ancillary":
            descriptor_count = 32
        raw = json.dumps(response, separators=(",", ":")).encode()
        if mutation == "truncated_data":
            raw += b" " * (guard.MAX_PACKET + 1)
        elif mutation == "duplicate_key":
            raw = raw[:-1] + b',"version":1}'
        ancillary = ([] if not descriptor_count else [
            (socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [bound.fileno()] * descriptor_count))])
        assert channel.sendmsg([raw], ancillary) == len(raw)
    finally:
        if channel is not None:
            channel.close()
        listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [
    "nonce", "pid", "fingerprint", "policy", "boot", "root", "extra", "bool_version",
    "two_fds", "zero_fds", "truncated_ancillary", "truncated_data", "duplicate_key",
])
async def test_rejected_response_closes_every_received_fd(tmp_path, address, mutation):
    root = tmp_path / "coord"
    root.mkdir(mode=0o700)
    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound.bind(address)
    server = asyncio.create_task(fake_reply(root, bound, mutation))
    try:
        await asyncio.sleep(0)  # Publish listener before acquire_lease checks its inode.
        with pytest.raises(guard.GuardError):
            await guard.acquire_lease(root, fingerprint=FP, policy=POLICY, boot_id=guard.kernel_boot_id())
        await asyncio.wait_for(server, 2)
    finally:
        if not server.done():
            server.cancel()
        await asyncio.gather(server, return_exceptions=True)
        bound.close()
    # An accidentally retained SCM_RIGHTS duplicate would still own this port.
    assert_port_available(address)


@pytest.mark.asyncio
async def test_cancellation_after_recvmsg_before_resume_closes_received_fd(tmp_path, address, monkeypatch):
    root = tmp_path / "coord"
    root.mkdir(mode=0o700)
    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound.bind(address)
    server = asyncio.create_task(fake_reply(root, bound, "valid"))
    task = None
    loop = asyncio.get_running_loop()
    original_add_reader = loop.add_reader

    def cancel_after_reader(fd, callback, *args):
        def received_then_cancel():
            callback(*args)  # recvmsg installs the descriptor and marks ready.
            task.cancel()   # Cancel before the awaiting acquire task can resume.
        original_add_reader(fd, received_then_cancel)

    try:
        await asyncio.sleep(0)
        monkeypatch.setattr(loop, "add_reader", cancel_after_reader)
        task = asyncio.create_task(guard.acquire_lease(
            root, fingerprint=FP, policy=POLICY, boot_id=guard.kernel_boot_id()))
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(server, 2)
    finally:
        monkeypatch.setattr(loop, "add_reader", original_add_reader)
        if task is not None and not task.done():
            task.cancel()
        if not server.done():
            server.cancel()
        await asyncio.gather(*(item for item in (task, server) if item is not None), return_exceptions=True)
        bound.close()
    assert_port_available(address)


def test_guardian_rejects_and_closes_ancillary_fds_in_request(tmp_path, address):
    root = tmp_path / "coord"
    other_address = _unused_address()
    assert other_address != address
    with guard.BrokerGuardian(root, fingerprint=FP, policy=POLICY) as service:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
            other.bind(other_address)
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
                channel.connect(str(root / guard.SOCKET_NAME))
                assert channel.sendmsg([b"{}"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                                 array.array("i", [other.fileno()]))]) == 2
                assert service.serve_once(timeout=.1) is False
        assert_port_available(other_address)
        assert_port_blocked(address)
    assert_port_available(address)

