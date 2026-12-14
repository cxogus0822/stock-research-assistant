"""Opt-in coordination for cooperating Toss clients; no automatic activation.

All clients must migrate before use. Does not probe or replace port 18764.
Callbacks must use raw, non-retrying transports and must not reenter this
coordinator. Lock order is token -> dispatch. Close after operations finish.
"""
from __future__ import annotations

import asyncio
import errno
import fcntl
import hashlib
import inspect
import json
import math
import os
import re
import stat
import time
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx


class CoordinationError(RuntimeError):
    """Fixed codes only; never credentials or broker response bodies."""


class CoordinationDeadline(CoordinationError):
    pass


class CoordinationTransportError(CoordinationError):
    """A transport failure; a dispatched POST may still have been accepted."""


class HandshakeTokenRejected(CoordinationError):
    """Only an explicit WS handshake HTTP 401 invalidates its token generation."""


class _YieldToForeground(Exception):
    pass


@dataclass(frozen=True)
class TokenSnapshot:
    value: str = field(repr=False)
    generation: str
    expires_at: float


def credential_fingerprint(client_id: str, client_secret: str) -> str:
    if not all(isinstance(v, str) and v for v in (client_id, client_secret)):
        raise CoordinationError("INVALID_CREDENTIAL_IDENTITY")
    encoded = json.dumps([client_id, client_secret], separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _number(value, *, positive=False):
    return (type(value) in (int, float) and math.isfinite(value)
            and (value > 0 if positive else value >= 0))


def coordination_policy_identity(group_intervals, global_interval, refresh_margin, *,
                                 protocol_revision="coordination-v2"):
    """One canonical rate/auth protocol identity for cache, guardian and clients."""
    if (not isinstance(group_intervals, dict) or "AUTH" not in group_intervals
            or any(not isinstance(key, str) or not re.fullmatch(r"[A-Z_]{1,32}", key)
                   or not _number(value) for key, value in group_intervals.items())
            or not _number(global_interval) or not _number(refresh_margin)
            or not isinstance(protocol_revision, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", protocol_revision)):
        raise CoordinationError("INVALID_COORDINATION_CONFIG")

    def number(value):
        return float(value) if value else 0.0

    encoded = json.dumps({
        "schema": 2, "protocol_revision": protocol_revision,
        "groups": {key: number(value) for key, value in group_intervals.items()},
        "global_interval": number(global_interval), "refresh_margin": number(refresh_margin),
    }, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _valid_token(value):
    return (isinstance(value, str) and len(value) <= 32768
            and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value) is not None)


class BrokerCoordinator:
    def __init__(self, root, *, fingerprint, boot_id, issuer, group_intervals,
                 global_interval=0.4, refresh_margin=60.0, clock=time.monotonic,
                 protocol_revision="coordination-v2"):
        if (not isinstance(fingerprint, str)
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or not isinstance(boot_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", boot_id)
                or not callable(issuer) or not callable(clock)
                or not isinstance(group_intervals, dict) or "AUTH" not in group_intervals
                or any(not isinstance(k, str) or not re.fullmatch(r"[A-Z_]{1,32}", k)
                       or not _number(v) for k, v in group_intervals.items())
                or not _number(global_interval) or not _number(refresh_margin)):
            raise CoordinationError("INVALID_COORDINATION_CONFIG")
        self.fingerprint, self.boot_id = fingerprint, boot_id
        self.issuer, self.clock = issuer, clock
        self.intervals = dict(group_intervals)
        self.global_interval, self.refresh_margin = global_interval, refresh_margin
        self.protocol_revision = protocol_revision
        self.policy = coordination_policy_identity(
            self.intervals, global_interval, refresh_margin, protocol_revision=protocol_revision)
        self.root = Path(root).absolute()
        self._fd = None
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                os.close(fd)
                raise CoordinationError("UNSAFE_COORDINATION_DIRECTORY")
            self._fd = fd
        except OSError:
            raise CoordinationError("UNSAFE_COORDINATION_DIRECTORY") from None

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _name(self, suffix):
        return self.fingerprint + "." + suffix

    def _open(self, name, *, create=False, exclusive=False, readonly=False):
        if self._fd is None:
            raise CoordinationError("COORDINATOR_CLOSED")
        flags = (os.O_RDONLY if readonly else os.O_RDWR) | os.O_NOFOLLOW | os.O_CLOEXEC
        if create:
            flags |= os.O_CREAT
        if exclusive:
            flags |= os.O_EXCL
        try:
            fd = os.open(name, flags, 0o600, dir_fd=self._fd)
        except FileNotFoundError:
            raise
        except OSError:
            raise CoordinationError("UNSAFE_COORDINATION_FILE") from None
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            os.close(fd)
            raise CoordinationError("UNSAFE_COORDINATION_FILE")
        return fd

    def _read(self, suffix):
        try:
            fd = self._open(self._name(suffix), readonly=True)
        except FileNotFoundError:
            return None
        try:
            data = bytearray()
            while len(data) <= 65536:
                part = os.read(fd, min(8192, 65537 - len(data)))
                if not part:
                    break
                data.extend(part)
            value = json.loads(data) if len(data) <= 65536 else None
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, UnicodeError):
            raise CoordinationError("INVALID_COORDINATION_STATE") from None
        finally:
            os.close(fd)

    def _write(self, suffix, value):
        name = self._name(suffix)
        try:
            existing = self._open(name, readonly=True)
        except FileNotFoundError:
            pass
        else:
            os.close(existing)
        temporary = self._name("temporary-" + uuid4().hex)
        fd = self._open(temporary, create=True, exclusive=True)
        try:
            remaining = memoryview(json.dumps(value, separators=(",", ":"), allow_nan=False).encode())
            while remaining:
                written = os.write(fd, remaining)
                if not written:
                    raise CoordinationError("COORDINATION_WRITE_FAILED")
                remaining = remaining[written:]
            os.fsync(fd)
            os.replace(temporary, name, src_dir_fd=self._fd, dst_dir_fd=self._fd)
            os.fsync(self._fd)
        finally:
            os.close(fd)
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=self._fd)

    def _check(self, deadline):
        if not _number(deadline, positive=True):
            raise CoordinationError("INVALID_DEADLINE")
        if self.clock() >= deadline:
            raise CoordinationDeadline("COORDINATION_DEADLINE")

    @staticmethod
    def _priority(priority):
        if priority not in {"foreground", "background"}:
            raise CoordinationError("INVALID_PRIORITY")

    async def _pause(self, deadline):
        self._check(deadline)
        await asyncio.sleep(min(0.02, max(0.0, deadline - self.clock())))

    def _foreground_pending(self):
        prefix = self._name("foreground-")
        for name in os.listdir(self._fd):
            if not name.startswith(prefix):
                continue
            try:
                fd = self._open(name)
            except FileNotFoundError:
                continue
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EACCES):
                        return True
                    raise
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=self._fd)
            finally:
                os.close(fd)
        return False

    @asynccontextmanager
    async def foreground_operation(self, *, deadline):
        self._check(deadline)
        temporary = self._name("registration-" + uuid4().hex)
        marker = self._name("foreground-" + uuid4().hex)
        fd = self._open(temporary, create=True, exclusive=True)
        timeout = asyncio.timeout(deadline - self.clock())
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.replace(temporary, marker, src_dir_fd=self._fd, dst_dir_fd=self._fd)
            try:
                async with timeout:
                    yield
            except TimeoutError:
                if timeout.expired():
                    raise CoordinationDeadline("COORDINATION_DEADLINE") from None
                raise
        finally:
            for name in (marker, temporary):
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=self._fd)
            os.close(fd)

    @asynccontextmanager
    async def _registration(self, priority, deadline, *, auth_attempt=None):
        self._priority(priority)
        self._check(deadline)
        try:
            if priority == "foreground":
                async with self.foreground_operation(deadline=deadline):
                    yield
            else:
                yield
        except CoordinationDeadline:
            # The enclosing foreground timeout can cancel _exchange before its
            # own timer fires. Preserve an issued-but-unconfirmed auth outcome.
            if auth_attempt and auth_attempt.get("started") and not auth_attempt.get("completed"):
                raise CoordinationError("BROKER_AUTH_OUTCOME_UNKNOWN") from None
            raise

    @asynccontextmanager
    async def _lock(self, suffix, *, deadline, priority):
        fd = self._open(self._name(suffix), create=True)
        try:
            while True:
                self._check(deadline)
                if priority == "background" and self._foreground_pending():
                    raise _YieldToForeground
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES):
                        raise
                await self._pause(deadline)
            if priority == "background" and self._foreground_pending():
                raise _YieldToForeground
            yield
        finally:
            os.close(fd)

    def _token(self):
        state = self._read("token.json")
        if state is None:
            return None
        if type(state.get("schema")) is not int or state["schema"] != 1 or state.get("fingerprint") != self.fingerprint:
            raise CoordinationError("INVALID_TOKEN_CACHE")
        if state.get("boot_id") != self.boot_id:
            return None
        value, generation = state.get("token"), state.get("generation")
        issued, expires = state.get("issued_at"), state.get("expires_at")
        if (not _valid_token(value)
                or not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation)
                or not _number(issued) or not _number(expires, positive=True)
                or issued > self.clock() or expires <= issued):
            raise CoordinationError("INVALID_TOKEN_CACHE")
        if expires <= self.clock() + self.refresh_margin:
            return None
        return TokenSnapshot(value, generation, expires)

    def _rate(self):
        if coordination_policy_identity(
                self.intervals, self.global_interval, self.refresh_margin,
                protocol_revision=self.protocol_revision) != self.policy:
            raise CoordinationError("INVALID_RATE_STATE_OR_POLICY")
        state = self._read("rate.json")
        if state is None or state.get("boot_id") != self.boot_id:
            return dict(schema=1, fingerprint=self.fingerprint, boot_id=self.boot_id,
                        policy=self.policy, global_next=0.0, groups={})
        if (type(state.get("schema")) is not int or state["schema"] != 1 or state.get("fingerprint") != self.fingerprint
                or state.get("policy") != self.policy
                or not _number(state.get("global_next"))
                or not isinstance(state.get("groups"), dict)
                or any(k not in self.intervals or not _number(v) for k, v in state["groups"].items())):
            raise CoordinationError("INVALID_RATE_STATE_OR_POLICY")
        return state

    async def _permit(self, group, *, deadline, priority):
        if group not in self.intervals:
            raise CoordinationError("UNKNOWN_RATE_GROUP")
        while True:
            self._check(deadline)
            if priority == "background" and self._foreground_pending():
                raise _YieldToForeground
            state = self._rate()
            target = max(state["global_next"], state["groups"].get(group, 0.0))
            now = self.clock()
            if now >= target:
                state["global_next"] = now + self.global_interval
                state["groups"][group] = now + self.intervals[group]
                self._write("rate.json", state)
                return
            await self._pause(deadline)

    @staticmethod
    def _header(response, key):
        try:
            value = float(response.headers[key])
            return value if _number(value) else None
        except (KeyError, TypeError, ValueError):
            return None

    def _response_budget(self, response, group):
        state = self._rate()
        limit = self._header(response, "x-ratelimit-limit")
        remaining = self._header(response, "x-ratelimit-remaining")
        reset = self._header(response, "x-ratelimit-reset")
        retry = self._header(response, "retry-after")
        cooldown = 1.0 / limit if limit and limit > 0 else 0.0
        if retry is not None:
            cooldown = max(cooldown, retry)
        if response.status_code == 429 or remaining == 0:
            cooldown = max(cooldown, reset or 0.0, 1.0 if response.status_code == 429 else 0.0)
        state["groups"][group] = max(state["groups"].get(group, 0.0), self.clock() + cooldown)
        self._write("rate.json", state)

    async def _exchange(self, callback, deadline):
        self._check(deadline)

        async def once():
            response = None
            try:
                response = await callback()
                if not isinstance(response, httpx.Response):
                    raise CoordinationError("INVALID_BROKER_RESPONSE")
                await response.aread()
                response.extensions["broker_received_at"] = datetime.now(timezone.utc).isoformat()
                return response
            finally:
                if isinstance(response, httpx.Response):
                    await response.aclose()

        try:
            return await asyncio.wait_for(once(), timeout=deadline - self.clock())
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            raise CoordinationDeadline("COORDINATION_DEADLINE") from None
        except CoordinationError:
            raise
        except httpx.TransportError:
            raise CoordinationTransportError("BROKER_TRANSPORT_FAILED") from None
        except _YieldToForeground:
            raise
        except Exception:
            raise CoordinationError("BROKER_REQUEST_FAILED") from None

    async def _token_locked(self, *, deadline, priority, auth_attempt=None):
        # A cached token must not bypass incompatible rate or refresh policy.
        # The token lock serializes cooperating clients; rate files replace atomically.
        rate = self._read("rate.json")
        token = self._read("token.json")
        if (token is not None and token.get("boot_id") == self.boot_id
                and (rate is None or rate.get("boot_id") != self.boot_id)):
            raise CoordinationError("INVALID_RATE_STATE_OR_POLICY")
        self._rate()
        cached = self._token()
        if cached is not None:
            return cached
        async with self._lock("dispatch.lock", deadline=deadline, priority=priority):
            await self._permit("AUTH", deadline=deadline, priority=priority)
            issued = self.clock()

            async def issue():
                if priority == "background" and self._foreground_pending():
                    raise _YieldToForeground
                if auth_attempt is not None:
                    auth_attempt.update(started=True, completed=False)
                return await self.issuer()

            try:
                response = await self._exchange(issue, deadline)
            except (CoordinationTransportError, CoordinationDeadline):
                # Issuance may have revoked the old token even without a reply.
                # Neither GET nor WS retry may silently reissue authentication.
                raise CoordinationError("BROKER_AUTH_OUTCOME_UNKNOWN") from None
            self._response_budget(response, "AUTH")
            if response.status_code != 200:
                raise CoordinationError("BROKER_AUTH_FAILED")
            try:
                payload = response.json()
                value, ttl = payload["access_token"], payload["expires_in"]
                if (not _valid_token(value)
                        or not _number(ttl, positive=True)
                        or issued + ttl <= self.clock() + self.refresh_margin):
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                raise CoordinationError("INVALID_BROKER_AUTH_RESPONSE") from None
            generation = uuid4().hex
            self._write("token.json", dict(schema=1, fingerprint=self.fingerprint,
                        boot_id=self.boot_id, token=value, generation=generation,
                        issued_at=issued, expires_at=issued + ttl))
            if auth_attempt is not None:
                auth_attempt["completed"] = True
            return TokenSnapshot(value, generation, issued + ttl)

    async def get_token(self, *, deadline, priority="foreground"):
        attempt = {}
        async with self._registration(priority, deadline, auth_attempt=attempt):
            while True:
                try:
                    async with self._lock("token.lock", deadline=deadline, priority=priority):
                        return await self._token_locked(deadline=deadline, priority=priority, auth_attempt=attempt)
                except _YieldToForeground:
                    await self._pause(deadline)

    @contextmanager
    def stream_slot(self):
        """One cooperating WS connection per root, held through close/reconnect.

        Account limits can span OAuth keys, so this lock is deliberately not
        fingerprint-specific. Never unlink a flock inode or steal a live slot.
        This does not account for other machines or unmigrated applications.
        """
        fd = self._open("websocket.lock", create=True)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES):
                    raise CoordinationError("COORDINATED_STREAM_ALREADY_RUNNING") from None
                raise CoordinationError("COORDINATED_STREAM_LOCK_FAILED") from None
            yield
        finally:
            os.close(fd)

    @asynccontextmanager
    async def handshake_token(self, *, deadline, priority="background"):
        """Hold token generation only through a bounded WS handshake.

        The caller must close any opened socket on exit/cancellation. Do not
        reconcile or consume the established stream inside this context.
        """
        attempt = {}
        async with self._registration(priority, deadline, auth_attempt=attempt):
            while True:
                try:
                    async with self._lock("token.lock", deadline=deadline, priority=priority):
                        token = await self._token_locked(deadline=deadline, priority=priority, auth_attempt=attempt)
                        self._check(deadline)
                        timeout = asyncio.timeout(deadline - self.clock())
                        try:
                            async with timeout:
                                yield token
                        except HandshakeTokenRejected:
                            self._invalidate_locked(token.generation)
                            raise
                        except TimeoutError:
                            if timeout.expired():
                                raise CoordinationDeadline("COORDINATION_DEADLINE") from None
                            raise
                        return
                except _YieldToForeground:
                    await self._pause(deadline)

    def _invalidate_locked(self, generation):
        state = self._read("token.json")
        if (state is None or state.get("fingerprint") != self.fingerprint
                or state.get("boot_id") != self.boot_id or state.get("generation") != generation):
            return False
        os.unlink(self._name("token.json"), dir_fd=self._fd)
        os.fsync(self._fd)
        return True

    async def invalidate_if_generation(self, generation, *, deadline):
        if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
            raise CoordinationError("INVALID_GENERATION")
        async with self._registration("foreground", deadline):
            async with self._lock("token.lock", deadline=deadline, priority="foreground"):
                return self._invalidate_locked(generation)

    @staticmethod
    def _request_allowed(request, before_send):
        url = request.url
        if (url.scheme != "https" or url.host != "openapi.tossinvest.com"
                or url.port not in (None, 443) or url.username or url.password
                or not url.path.startswith("/api/v1/") or request.method not in {"GET", "POST"}):
            raise CoordinationError("BROKER_REQUEST_NOT_ALLOWED")
        if request.extensions.get("broker_dispatched"):
            raise CoordinationError("BROKER_REQUEST_ALREADY_DISPATCHED")
        if request.method == "POST" and not callable(before_send):
            raise CoordinationError("POST_REQUIRES_PRE_DISPATCH_CHECK")
        if before_send is not None and not callable(before_send):
            raise CoordinationError("INVALID_PRE_DISPATCH_CHECK")
        if before_send is not None and any(
                inspect.iscoroutinefunction(callback) or inspect.isasyncgenfunction(callback)
                for callback in (before_send, getattr(before_send, "__call__", None))):
            raise CoordinationError("PRE_DISPATCH_MUST_BE_SYNCHRONOUS")

    @staticmethod
    def _final_check(before_send):
        if before_send is None:
            return
        try:
            allowed = before_send()
        except Exception:
            raise CoordinationError("PRE_DISPATCH_REJECTED") from None
        if inspect.isawaitable(allowed):
            if inspect.iscoroutine(allowed):
                allowed.close()
            raise CoordinationError("PRE_DISPATCH_MUST_BE_SYNCHRONOUS")
        if allowed is not True:
            raise CoordinationError("PRE_DISPATCH_REJECTED")

    async def send_once(self, request, send, *, group, deadline,
                        priority="foreground", before_send=None):
        """One buffered response, never retry (even 401/429).

        After broker_dispatched=True, cancellation/errors may mean submission;
        the caller must reconcile, never resend blindly.
        """
        self._request_allowed(request, before_send)
        if group not in self.intervals or group == "AUTH" or not callable(send):
            raise CoordinationError("INVALID_DISPATCH_GROUP_OR_TRANSPORT")
        # Authorization callbacks must be repeatable and side-effect free:
        # reject before OAuth, then recheck after every auth/rate wait.
        self._final_check(before_send)
        attempt = {}
        async with self._registration(priority, deadline, auth_attempt=attempt):
            while True:
                try:
                    async with self._lock("token.lock", deadline=deadline, priority=priority):
                        token = await self._token_locked(deadline=deadline, priority=priority, auth_attempt=attempt)
                        async with self._lock("dispatch.lock", deadline=deadline, priority=priority):
                            await self._permit(group, deadline=deadline, priority=priority)
                            if self.clock() + self.refresh_margin >= token.expires_at:
                                raise _YieldToForeground

                            async def dispatch():
                                # This executes inside _exchange's scheduled task,
                                # after all scheduling/permit waits, just before raw send.
                                self._check(deadline)
                                self._request_allowed(request, before_send)
                                if priority == "background" and self._foreground_pending():
                                    raise _YieldToForeground
                                if self.clock() + self.refresh_margin >= token.expires_at:
                                    raise CoordinationError("TOKEN_EXPIRED_BEFORE_DISPATCH")
                                self._final_check(before_send)
                                self._check(deadline)
                                request.headers["Authorization"] = "Bearer " + token.value
                                request.extensions["broker_token_generation"] = token.generation
                                request.extensions["broker_dispatched"] = True
                                return await send(request)

                            response = await self._exchange(dispatch, deadline)
                            self._response_budget(response, group)
                            if response.status_code == 401:
                                self._invalidate_locked(token.generation)
                            return response
                except _YieldToForeground:
                    await self._pause(deadline)
