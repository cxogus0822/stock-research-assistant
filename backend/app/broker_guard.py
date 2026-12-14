"""Linux broker ownership leases; local IPC only, never broker authentication.

The guardian retains the legacy bound socket and sends a duplicate to each
participant. Killing the guardian therefore cannot admit a legacy token owner
while a participant still owns a lease. No automatic unlink, restart, join
fallback, environment activation, or service installation is provided here.
"""
from __future__ import annotations

import array
import asyncio
import errno
import json
import os
import re
import select
import socket
import stat
import struct
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

from backend.app.toss import BrokerError

LEGACY_ADDRESS = ("127.0.0.1", 18764)
SOCKET_NAME = "guardian.sock"
MAX_PACKET = 4096
ANCILLARY_SIZE = socket.CMSG_SPACE(16 * array.array("i").itemsize)


class GuardError(BrokerError):
    pass


def kernel_boot_id():
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if str(UUID(value)) != value:
            raise ValueError
        return value
    except (OSError, ValueError):
        raise GuardError("BROKER_GUARD_BOOT_ID_UNAVAILABLE") from None


def _identity(value):
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise GuardError("BROKER_GUARD_INVALID_IDENTITY")
    return value


def _directory(root, *, create=False):
    fd = None
    try:
        if create:
            Path(root).mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError
        return fd, (info.st_dev, info.st_ino)
    except (OSError, ValueError):
        if fd is not None:
            os.close(fd)
        raise GuardError("BROKER_GUARD_UNSAFE_DIRECTORY") from None


def _path(fd):
    # Anchor both bind and connect to the opened directory, not a replaceable
    # pathname. This also avoids Unix sockaddr length limits on long projects.
    return f"/proc/self/fd/{fd}/{SOCKET_NAME}"


def _peer(channel):
    pid, uid, _ = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if pid <= 0 or uid != os.getuid():
        raise GuardError("BROKER_GUARD_PEER_REJECTED")
    return pid


def _descriptors(ancillary):
    descriptors, invalid = [], False
    for level, kind, data in ancillary:
        if (level, kind) != (socket.SOL_SOCKET, socket.SCM_RIGHTS):
            invalid = True
            continue
        values = array.array("i")
        length = len(data) - len(data) % values.itemsize
        values.frombytes(data[:length])
        descriptors.extend(values)
        invalid |= length != len(data)
    return descriptors, invalid


def _close_descriptors(descriptors):
    for fd in descriptors:
        try:
            os.close(fd)
        except OSError:
            pass


def _packet(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise GuardError("BROKER_GUARD_INVALID_PACKET") from None


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _validate_socket(bound):
    try:
        if (bound.family != socket.AF_INET
                or bound.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
                or bound.getsockname() != LEGACY_ADDRESS
                or bound.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) != 0
                or bound.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) != 0
                or os.get_inheritable(bound.fileno())
                or (hasattr(socket, "SO_REUSEPORT")
                    and bound.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT) != 0)):
            raise ValueError
        try:
            bound.getpeername()
        except OSError as exc:
            if exc.errno != errno.ENOTCONN:
                raise
        else:
            raise ValueError
    except (OSError, ValueError):
        raise GuardError("BROKER_GUARD_INVALID_LEASE") from None


def _bind_legacy():
    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        bound.bind(LEGACY_ADDRESS)
        _validate_socket(bound)
        return bound
    except BaseException:
        bound.close()
        raise


@dataclass(frozen=True)
class GuardLease:
    directory: tuple[int, int]
    boot_id: str
    fingerprint: str
    policy: str
    guardian_pid: int
    owner_pid: int
    _socket: socket.socket = field(repr=False, compare=False)

    def getsockname(self):
        if os.getpid() != self.owner_pid:
            raise GuardError("BROKER_GUARD_FORKED_LEASE")
        _validate_socket(self._socket)
        return self._socket.getsockname()

    def close(self):
        self._socket.close()


class BrokerGuardian:
    """Synchronous local daemon primitive; serve_once has bounded peer waits."""

    def __init__(self, root, *, fingerprint, policy):
        self.root = Path(root).absolute()
        self.fingerprint, self.policy = _identity(fingerprint), _identity(policy)
        self._bound = self._listener = None
        self._root_fd = None
        self._socket_inode = None
        self._used = False

    def __enter__(self):
        if self._used:
            raise GuardError("BROKER_GUARD_ALREADY_USED")
        self._used = True
        try:
            # An old engine/reader holding 18764 prevents all cache/IPC setup.
            self._bound = _bind_legacy()
            self._pid, self._boot = os.getpid(), kernel_boot_id()
            self._root_fd, self._directory = _directory(self.root, create=True)
            self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            self._listener.bind(_path(self._root_fd))  # Never remove an existing endpoint.
            info = os.stat(SOCKET_NAME, dir_fd=self._root_fd, follow_symlinks=False)
            self._socket_inode = (info.st_dev, info.st_ino)
            os.chmod(_path(self._root_fd), 0o600, follow_symlinks=False)
            self._listener.listen(16)
            self._listener.setblocking(False)
            return self
        except BaseException:
            self.close()
            raise

    def _request(self, nonce):
        return {"version": 1, "nonce": nonce, "root": list(self._directory),
                "boot_id": self._boot, "fingerprint": self.fingerprint, "policy": self.policy}

    def serve_once(self, timeout=0.1):
        if (self._listener is None or self._bound is None or os.getpid() != self._pid
                or kernel_boot_id() != self._boot):
            raise GuardError("BROKER_GUARD_NOT_RUNNING")
        if not select.select([self._listener], [], [], timeout)[0]:
            return False
        channel, _ = self._listener.accept()
        descriptors = []
        try:
            channel.settimeout(0.5)
            _peer(channel)
            raw, ancillary, flags, _ = channel.recvmsg(MAX_PACKET, ANCILLARY_SIZE, socket.MSG_CMSG_CLOEXEC)
            descriptors, invalid = _descriptors(ancillary)
            if invalid or descriptors or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
                raise GuardError("BROKER_GUARD_INVALID_PACKET")
            request = _packet(raw)
            nonce = request.get("nonce")
            if (not isinstance(nonce, str) or re.fullmatch(r"[a-f0-9]{32}", nonce) is None
                    or request != self._request(nonce)
                    or type(request.get("version")) is not int
                    or any(type(v) is not int for v in request.get("root", []))):
                raise GuardError("BROKER_GUARD_IDENTITY_MISMATCH")
            _validate_socket(self._bound)
            response = _encode({**self._request(nonce), "guardian_pid": self._pid})
            sent = channel.sendmsg([response], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                               array.array("i", [self._bound.fileno()]))])
            if sent != len(response):
                raise GuardError("BROKER_GUARD_INCOMPLETE_PACKET")
            return True
        except (OSError, GuardError, ValueError):
            # A rejected peer cannot stop other clients. No response body or
            # request contents are logged; the peer receives no lease.
            return False
        finally:
            _close_descriptors(descriptors)
            channel.close()

    def close(self):
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        if self._root_fd is not None:
            try:
                info = os.stat(SOCKET_NAME, dir_fd=self._root_fd, follow_symlinks=False)
                if (info.st_dev, info.st_ino) == self._socket_inode and stat.S_ISSOCK(info.st_mode):
                    os.unlink(SOCKET_NAME, dir_fd=self._root_fd)
            except FileNotFoundError:
                pass
            finally:
                os.close(self._root_fd)
                self._root_fd = None
        if self._bound is not None:
            self._bound.close()
            self._bound = None

    def __exit__(self, *_):
        self.close()


async def _receive(channel):
    loop = asyncio.get_running_loop()
    ready, received = loop.create_future(), []

    def readable():
        try:
            packet = channel.recvmsg(MAX_PACKET, ANCILLARY_SIZE, socket.MSG_CMSG_CLOEXEC)
        except BlockingIOError:
            return
        except OSError as exc:
            loop.remove_reader(channel.fileno())
            if not ready.done():
                ready.set_exception(exc)
        else:
            received.append(packet)
            loop.remove_reader(channel.fileno())
            if not ready.done():
                ready.set_result(None)

    loop.add_reader(channel.fileno(), readable)
    try:
        await ready
        return received.pop()
    finally:
        loop.remove_reader(channel.fileno())
        # Cancellation may arrive after recvmsg installed FDs but before the
        # waiting coroutine resumed. That ownership must not be lost.
        for packet in received:
            _close_descriptors(_descriptors(packet[1])[0])


async def acquire_lease(root, *, fingerprint, policy, boot_id):
    """Join once in at most one second; no thread/late-result descriptor leak."""
    fingerprint, policy = _identity(fingerprint), _identity(policy)
    if boot_id != kernel_boot_id():
        raise GuardError("BROKER_GUARD_BOOT_MISMATCH")
    root_fd, directory = _directory(root)
    channel, bound, descriptors = None, None, []
    try:
        info = os.stat(SOCKET_NAME, dir_fd=root_fd, follow_symlinks=False)
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise GuardError("BROKER_GUARD_UNSAFE_ENDPOINT")
        channel = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        channel.setblocking(False)
        request = {"version": 1, "nonce": uuid4().hex, "root": list(directory),
                   "boot_id": boot_id, "fingerprint": fingerprint, "policy": policy}
        async with asyncio.timeout(1):
            loop = asyncio.get_running_loop()
            await loop.sock_connect(channel, _path(root_fd))
            peer_pid = _peer(channel)
            await loop.sock_sendall(channel, _encode(request))
            raw, ancillary, flags, _ = await _receive(channel)
            descriptors, invalid = _descriptors(ancillary)
            if (invalid or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                    or len(descriptors) != 1):
                raise GuardError("BROKER_GUARD_INVALID_PACKET")
            response = _packet(raw)
            if (response != {**request, "guardian_pid": peer_pid}
                    or type(response.get("guardian_pid")) is not int
                    or type(response.get("version")) is not int
                    or any(type(v) is not int for v in response.get("root", []))):
                raise GuardError("BROKER_GUARD_IDENTITY_MISMATCH")
            bound = socket.socket(fileno=descriptors[-1])
            descriptors.pop()
            _validate_socket(bound)
            lease = GuardLease(directory, boot_id, fingerprint, policy, peer_pid, os.getpid(), bound)
            bound = None
            return lease
    except (OSError, TimeoutError):
        raise GuardError("BROKER_GUARD_UNAVAILABLE") from None
    finally:
        _close_descriptors(descriptors)
        if bound is not None:
            bound.close()
        if channel is not None:
            channel.close()
        os.close(root_fd)
