"""Explicit, process-owned broker sessions. No environment switch or activation.

The default runtime owns legacy port 18764 itself. Explicit guardian=True joins
a local guardian and retains a duplicate of that socket through all sessions.
All production participants must migrate together; old Discord processes would
correctly refuse broker work while either runtime owns the port.
"""
from __future__ import annotations

import asyncio
import math
import os
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import httpx

from backend.app import broker_guard
from backend.app.broker_coordination import (
    CoordinationError,
    coordination_policy_identity,
    credential_fingerprint,
)
from backend.app.broker_http import BrokerHTTP, HTTPPolicy, shared_policy_identity
from backend.app.toss import BrokerError, TossClient

_FAILED_LEGACY_CLEANUPS = []
_FAILED_RUNTIMES = set()
_CLEANUP_TASKS = set()


class BrokerBusy(OSError):
    """Only failure to acquire the legacy broker ownership port."""


def _legacy_lock():
    lock = socket.socket()
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            lock.bind(broker_guard.LEGACY_ADDRESS)
        except OSError:
            raise BrokerBusy("BROKER_BUSY") from None
    except BaseException:
        lock.close()
        raise
    return lock


def _boot_id():
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if str(UUID(value)) != value:
            raise ValueError
        return value
    except (OSError, ValueError, AttributeError):
        raise BrokerError("BROKER_BOOT_ID_UNAVAILABLE") from None


def _fingerprint(config):
    return credential_fingerprint(config.toss_client_id.get_secret_value(),
                                  config.toss_client_secret.get_secret_value())


def _operation_policy(priority, operation_timeout):
    if (not isinstance(priority, str) or priority not in {"foreground", "background"}
            or type(operation_timeout) not in (int, float)
            or not math.isfinite(operation_timeout) or not 0 < operation_timeout <= 1800):
        raise BrokerError("INVALID_BROKER_OPERATION_POLICY")


async def _finish_close(client, completed, shared=None):
    """Keep ownership through normal cancellation; never retry a failed close.

    A second cancellation or a cleanup error propagates. The shared runtime
    retains its failed session and port in that case instead of declaring a
    successful shutdown. The caller must terminate that runtime process.
    """
    async def cleanup():
        async with asyncio.timeout(5):
            await client.close()
            if isinstance(shared, BrokerHTTP):
                await shared.aclose()
            completed()

    task = asyncio.create_task(cleanup())
    _CLEANUP_TASKS.add(task)

    def consume(done):
        _CLEANUP_TASKS.discard(done)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(consume)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.shield(task)
        raise


class BrokerRuntime:
    """One-shot runtime, explicitly scoped around every HTTP/WS consumer.

    Foreground scopes belong to bounded broker operations; a long-lived PAPER
    session uses background priority. Session children must finish before the
    owner exits. Shutdown with active or failed cleanup sessions keeps the port
    and refuses new sessions. There is no force-unlock or uncoordinated fallback.
    """

    def __init__(self, root, config, *, guardian=False):
        if type(guardian) is not bool:
            raise BrokerError("INVALID_BROKER_RUNTIME_MODE")
        self.root = Path(root).absolute()
        self._guardian = guardian
        self._config = config
        self._lock = None
        self._sentinel = None
        self._sessions = {}
        self._state = "NEW"

    async def __aenter__(self):
        if self._state != "NEW":
            raise BrokerError("BROKER_RUNTIME_ALREADY_USED")
        self._state = "STARTING"
        try:
            # Direct ownership checks exclusion before credentials. Joining a
            # guardian needs the expected identity, but creates no cache/client
            # and issues no token until the lease is verified.
            if not self._guardian:
                self._lock = _legacy_lock()
            self._loop = asyncio.get_running_loop()
            self._pid = os.getpid()
            self._root = self.root
            self._boot = _boot_id()
            self._identity = _fingerprint(self._config)
            self._policy = shared_policy_identity()
            if self._guardian:
                self._lock = await broker_guard.acquire_lease(
                    self._root, fingerprint=self._identity, policy=self._policy,
                    boot_id=self._boot)
                try:
                    directory = self._root.stat(follow_symlinks=False)
                    if ((directory.st_dev, directory.st_ino) != self._lock.directory
                            or self.root != self._root
                            or _fingerprint(self._config) != self._identity
                            or shared_policy_identity() != self._policy):
                        raise ValueError
                except (OSError, ValueError, CoordinationError):
                    raise BrokerError("BROKER_RUNTIME_BINDING_CHANGED") from None
            self._sentinel = BrokerHTTP(
                HTTPPolicy(self._root, self._boot),
                client_id=self._config.toss_client_id.get_secret_value(),
                client_secret=self._config.toss_client_secret.get_secret_value())
            if (self._sentinel.coordinator.policy != self._policy
                    or self._sentinel.coordinator.fingerprint != self._identity):
                raise BrokerError("BROKER_RUNTIME_POLICY_CHANGED")
            directory = os.fstat(self._sentinel.coordinator._fd)
            self._directory = (directory.st_dev, directory.st_ino)
            if self._guardian and (
                    self._lock.directory != self._directory
                    or self._lock.policy != self._sentinel.coordinator.policy):
                raise BrokerError("BROKER_RUNTIME_BINDING_CHANGED")
            self._state = "OPEN"
            return self
        except BaseException:
            self._state = "CLOSED"
            if self._sentinel is not None:
                await self._sentinel.aclose()
            if self._lock is not None:
                self._lock.close()
            raise

    def _check(self, config):
        try:
            if self._state != "OPEN":
                raise ValueError
            directory = self._root.stat(follow_symlinks=False)
            if (asyncio.get_running_loop() is not self._loop or os.getpid() != self._pid
                    or self.root != self._root or _boot_id() != self._boot
                    or (directory.st_dev, directory.st_ino) != self._directory
                    or _fingerprint(config) != self._identity
                    or shared_policy_identity() != self._policy
                    or self._lock.getsockname() != broker_guard.LEGACY_ADDRESS):
                raise ValueError
        except (OSError, ValueError, AttributeError, CoordinationError, BrokerError):
            raise BrokerError("BROKER_RUNTIME_BINDING_CHANGED")

    async def close(self):
        if self._state == "CLOSED":
            return
        if self._state == "NEW":
            self._state = "CLOSED"
            return
        if self._sessions:
            self._state = "DRAINING"
            _FAILED_RUNTIMES.add(self)
            raise BrokerError("BROKER_RUNTIME_SESSIONS_ACTIVE")
        # Close the coordinator descriptor before releasing legacy exclusion.
        self._state = "DRAINING"
        _FAILED_RUNTIMES.add(self)
        if self._sentinel is not None:
            await self._sentinel.aclose()
        if self._lock is not None:
            self._lock.close()
        self._state = "CLOSED"
        _FAILED_RUNTIMES.discard(self)

    def validate_session(self, client, config):
        """Verify a borrowed client still belongs to this live ownership lease."""
        self._check(config)
        if (getattr(client, "_broker_runtime", None) is not self
                or not any(value is client for value in self._sessions.values())):
            raise BrokerError("BROKER_RUNTIME_SESSION_NOT_ACTIVE")

    async def __aexit__(self, *_):
        await self.close()

    @asynccontextmanager
    async def session(self, config, *, client_factory=TossClient,
                      priority="foreground", operation_timeout=120, transport=None, read_only=False):
        _operation_policy(priority, operation_timeout)
        self._check(config)
        policy = HTTPPolicy(self._root, self._boot, priority=priority,
                            request_timeout=10.0 if priority == "foreground" else 2.0,
                            read_only=read_only)
        kwargs = {"coordination": policy}
        if transport is not None:
            kwargs["transport"] = transport
        client = client_factory(config, **kwargs)
        shared = getattr(client, "_coordinated_http", None)
        key = object()
        self._sessions[key] = client
        cleaned = False

        def completed():
            nonlocal cleaned
            cleaned = True

        try:
            if (not isinstance(client, TossClient) or not isinstance(shared, BrokerHTTP)
                    or shared.policy != policy or shared.coordinator.fingerprint != self._identity
                    or shared.coordinator.policy != self._policy
                    or coordination_policy_identity(
                        shared.coordinator.intervals, shared.coordinator.global_interval,
                        shared.coordinator.refresh_margin,
                        protocol_revision=shared.coordinator.protocol_revision) != self._policy
                    or type(client.http) is not httpx.AsyncClient
                    or client.http._transport is not shared or client.http._mounts
                    or client.http.auth is not None or client.http.follow_redirects
                    or any(client.http.event_hooks.values())):
                raise BrokerError("BROKER_RUNTIME_CLIENT_NOT_COORDINATED")
            directory = os.fstat(shared.coordinator._fd)
            if (directory.st_dev, directory.st_ino) != self._directory:
                raise BrokerError("BROKER_RUNTIME_BINDING_CHANGED")
            client._broker_runtime = self
            if priority == "foreground":
                async with shared.foreground_operation(deadline=time.monotonic() + operation_timeout):
                    yield client
            else:
                yield client
        except CoordinationError as exc:
            raise BrokerError(str(exc)) from None
        finally:
            try:
                await _finish_close(client, completed, shared)
            finally:
                if cleaned:
                    self._sessions.pop(key)
                else:
                    self._state = "DRAINING"
                    _FAILED_RUNTIMES.add(self)


@asynccontextmanager
async def broker_session(config, *, runtime=None, client_factory=TossClient,
                         priority="foreground", operation_timeout=120, transport=None):
    """Migrate callers without changing the default client/ownership behavior."""
    _operation_policy(priority, operation_timeout)
    if runtime is not None:
        if not isinstance(runtime, BrokerRuntime):
            raise BrokerError("BROKER_RUNTIME_REQUIRED")
        async with runtime.session(config, client_factory=client_factory, priority=priority,
                                   operation_timeout=operation_timeout, transport=transport) as client:
            yield client
        return
    lock = _legacy_lock()
    client = None
    cleaned = False

    def completed():
        nonlocal cleaned
        cleaned = True

    try:
        client = (client_factory(config) if transport is None
                  else client_factory(config, transport=transport))
        yield client
    finally:
        try:
            if client is not None:
                await _finish_close(client, completed)
        finally:
            if client is None or cleaned:
                lock.close()
            else:
                # Preserve exclusion if cleanup failed or was cancelled twice.
                # No automatic recovery may issue a replacement token here.
                _FAILED_LEGACY_CLEANUPS.append((lock, client))
