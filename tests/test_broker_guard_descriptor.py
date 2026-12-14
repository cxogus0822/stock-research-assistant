"""Valid guardian metadata with invalid FD payloads; local temporary OS objects only."""
from __future__ import annotations

import asyncio
import os
import socket

import pytest

import backend.app.broker_guard as guard
from tests.test_broker_guard import FP, POLICY, assert_port_available, fake_reply
from tests.test_broker_guard import address as address


def descriptor_identity(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


def open_descriptors_for(identity):
    """Count this unique temporary object's refs, not unrelated process FDs."""
    count = 0
    for name in os.listdir("/proc/self/fd"):
        try:
            count += descriptor_identity(int(name)) == identity
        except OSError:
            # The directory enumeration FD has already closed.
            pass
    return count


async def reject_valid_metadata_with_fd(root, source, code):
    root.mkdir(mode=0o700)
    identity = descriptor_identity(source.fileno())
    assert open_descriptors_for(identity) == 1
    server = asyncio.create_task(fake_reply(root, source, "valid"))
    try:
        await asyncio.sleep(0)  # Fake guardian publishes its private endpoint.
        with pytest.raises(guard.GuardError, match=code):
            await guard.acquire_lease(
                root, fingerprint=FP, policy=POLICY, boot_id=guard.kernel_boot_id())
        await asyncio.wait_for(server, 2)
    finally:
        if not server.done():
            server.cancel()
        await asyncio.gather(server, return_exceptions=True)
    # Only the original sending FD may remain. A rejected receive must own none.
    assert open_descriptors_for(identity) == 1
    return identity


@pytest.mark.asyncio
async def test_regular_file_fd_is_closed_when_socket_constructor_rejects_it(tmp_path, address):
    path = tmp_path / "not-a-socket"
    path.write_bytes(b"temporary non-secret test bytes")
    with path.open("rb") as source:
        identity = await reject_valid_metadata_with_fd(
            tmp_path / "coord", source, "BROKER_GUARD_UNAVAILABLE")
    assert open_descriptors_for(identity) == 0
    assert path.read_bytes() == b"temporary non-secret test bytes"
    assert_port_available(address)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "wrong_tcp_port", "udp", "unix", "unbound", "listening", "reuseaddr", "reuseport",
])
async def test_invalid_socket_fd_is_closed_and_underlying_port_is_reusable(tmp_path, address, kind):
    if kind == "reuseport" and not hasattr(socket, "SO_REUSEPORT"):
        pytest.skip("SO_REUSEPORT is unavailable on this platform")
    family = socket.AF_UNIX if kind == "unix" else socket.AF_INET
    socktype = socket.SOCK_DGRAM if kind == "udp" else socket.SOCK_STREAM
    source = socket.socket(family, socktype)
    actual_address = None
    try:
        if kind == "unix":
            source.bind(str(tmp_path / "invalid-unix-stream.sock"))
        elif kind == "wrong_tcp_port":
            source.bind(("127.0.0.1", 0))
            actual_address = source.getsockname()
            # Avoid a rare kernel reallocation of the fixture's released port.
            while actual_address == address:
                source.close()
                source = socket.socket(family, socktype)
                source.bind(("127.0.0.1", 0))
                actual_address = source.getsockname()
        elif kind != "unbound":
            if kind in {"reuseaddr", "reuseport"}:
                option = socket.SO_REUSEADDR if kind == "reuseaddr" else socket.SO_REUSEPORT
                source.setsockopt(socket.SOL_SOCKET, option, 1)
            source.bind(address)
            actual_address = source.getsockname()
            if kind == "listening":
                source.listen(1)
        if actual_address is not None:
            assert actual_address[1] != 18764
        identity = await reject_valid_metadata_with_fd(
            tmp_path / "coord", source, "BROKER_GUARD_INVALID_LEASE")
    finally:
        source.close()
    assert open_descriptors_for(identity) == 0
    if actual_address is not None:
        # UDP is checked with UDP; every TCP variant with default, non-reuse TCP.
        with socket.socket(socket.AF_INET, socktype) as replacement:
            replacement.bind(actual_address)
    # Unix/unbound sockets cannot prove closure through TCP bind: inode refcount
    # above proves that both the original and transferred references are gone.
