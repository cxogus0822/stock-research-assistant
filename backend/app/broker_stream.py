"""Opt-in shared WS lifecycle. Default TossStream remains unchanged.

Toss AsyncAPI 1.2.2: authentication is checked at handshake; token expiry
does not require reconnecting an established stream. One local cooperating
connection is stricter than the broker's two-per-account limit. All processes
still need deployment migration; this module cannot exclude other machines.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from contextlib import asynccontextmanager

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from backend.app.broker_coordination import (
    CoordinationDeadline,
    CoordinationError,
    HandshakeTokenRejected,
)

URL = "wss://openapi-ws.tossinvest.com/ws/v1"
PING_SECONDS = 60.0
FRAME_TIMEOUT = 15.0
SHUTDOWN_NOTICE_TIMEOUT = 1.0
CLOSE_TIMEOUT = 3.0

# Suppress handshake debug headers even when the application's root logger
# enables DEBUG. Exceptions are converted to fixed public codes below.
_PRIVATE_LOGGER = logging.Logger("broker.stream.private", level=logging.CRITICAL + 1)
_PRIVATE_LOGGER.propagate = False


class _DirectConnect(connect):
    def process_redirect(self, exc):
        # No redirect, implicit reconnect iterator, proxy or alternate endpoint.
        if isinstance(exc, InvalidStatus) and 300 <= exc.response.status_code < 400:
            return CoordinationError("WS_REDIRECT_NOT_ALLOWED")
        return exc


class _Reconnect(Exception):
    pass


def subscription(declaration):
    if not isinstance(declaration, list) or not declaration:
        raise CoordinationError("WS_INVALID_DECLARATION")
    expected = set()
    for item in declaration:
        if (not isinstance(item, dict) or set(item) != {"type", "codes"}
                or item["type"] not in {"trade:us", "orderbook:us", "personal:order"}
                or not isinstance(item["codes"], list) or not item["codes"]):
            raise CoordinationError("WS_INVALID_DECLARATION")
        for code in item["codes"]:
            if (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", code)
                    or item["type"] + ":" + code in expected):
                raise CoordinationError("WS_INVALID_DECLARATION")
            expected.add(item["type"] + ":" + code)
    if len(expected) > 100:
        raise CoordinationError("WS_TOO_MANY_SUBSCRIPTIONS")
    # Freeze bytes and expected topics before any asynchronous wait.
    return json.dumps(declaration, separators=(",", ":")), frozenset(expected)


def frame(raw):
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or not isinstance(value.get("type"), str):
            raise ValueError
        return value
    except (ValueError, TypeError, UnicodeError):
        raise CoordinationError("WS_INVALID_FRAME") from None


async def _close(ws):
    try:
        await asyncio.wait_for(ws.close(), CLOSE_TIMEOUT)
    except Exception:
        # Forced transport teardown below is sufficient for reconnect. A close
        # failure must not mask a fatal validation/callback error from the body.
        pass
    finally:
        # An error or repeated cancellation must still tear down this socket
        # before another attempt can open. Never release a slot with it open.
        ws.transport.abort()


async def _callback(callback, *args):
    try:
        return await asyncio.wait_for(callback(*args), FRAME_TIMEOUT)
    except Exception:
        # Application/database failures are not transient socket failures and
        # must stop this worker without logging the callback's exception text.
        raise CoordinationError("WS_CALLBACK_FAILED") from None


async def _disconnected(callback):
    try:
        await asyncio.wait_for(callback("DISCONNECTED"), SHUTDOWN_NOTICE_TIMEOUT)
    except Exception:
        # Shutdown may stop the consumer while its status queue is full.
        # This final notice must not hide the cause or retain the stream slot.
        pass


class SharedStream:
    def __init__(self, client, declaration):
        self.http = client._coordinated_http
        if self.http is None:
            raise CoordinationError("WS_SHARED_CLIENT_REQUIRED")
        self.payload, self.topics = subscription(declaration)

    @asynccontextmanager
    async def connection(self):
        ws = None
        deadline = time.monotonic() + min(self.http.policy.request_timeout, 2.0)
        try:
            if self.http._closed:
                raise CoordinationError("COORDINATED_TRANSPORT_CLOSED")
            async with self.http.coordinator.handshake_token(
                    deadline=deadline, priority=self.http.policy.priority) as token:
                try:
                    ws = await _DirectConnect(
                        URL, additional_headers={"Authorization": "Bearer " + token.value},
                        proxy=None, open_timeout=max(.001, deadline - time.monotonic()),
                        close_timeout=2, max_queue=1024, ping_interval=30, ping_timeout=15,
                        logger=_PRIVATE_LOGGER)
                except InvalidStatus as exc:
                    status = exc.response.status_code
                    if status == 401:
                        raise HandshakeTokenRejected("WS_AUTH_REJECTED") from None
                    if status in (429, 503):
                        raise _Reconnect("WS_HANDSHAKE_TRANSIENT") from None
                    raise CoordinationError("WS_HANDSHAKE_REJECTED") from None
                except (OSError, TimeoutError):
                    raise _Reconnect("WS_HANDSHAKE_TRANSIENT") from None
                except InvalidHandshake:
                    raise CoordinationError("WS_HANDSHAKE_INVALID") from None
            # Reconciliation may itself need HTTP. The token lock and any
            # foreground registration have already been released here.
            yield ws
        finally:
            if ws is not None:
                await _close(ws)

    async def _consume(self, ws, on_message, on_status, reconcile):
        await asyncio.wait_for(ws.send(self.payload), FRAME_TIMEOUT)
        ack = frame(await asyncio.wait_for(ws.recv(), FRAME_TIMEOUT))
        subscribed = ack.get("subscribed")
        if (ack.get("type") != "subscriptions" or ack.get("rejected") != []
                or not isinstance(subscribed, list)
                or any(not isinstance(topic, str) for topic in subscribed)
                or len(subscribed) != len(set(subscribed))
                or set(subscribed) != self.topics):
            raise CoordinationError("WS_SUBSCRIPTION_NOT_CONFIRMED")
        await _callback(reconcile)
        await _callback(on_status, "CONNECTED")
        async for raw in ws:
            message = frame(raw)
            if message["type"] == "pong":
                continue
            if message["type"] == "error":
                error = message.get("error")
                if isinstance(error, dict) and error.get("code") == "server-shutdown":
                    raise _Reconnect("WS_SERVER_SHUTDOWN")
                raise CoordinationError("WS_SERVER_ERROR")
            if message["type"] != "message" or message.get("topic") not in self.topics:
                raise CoordinationError("WS_UNEXPECTED_MESSAGE")
            await _callback(on_message, message)
        raise _Reconnect("WS_CLOSED")

    @staticmethod
    async def _keepalive(ws):
        while True:
            await asyncio.sleep(PING_SECONDS)
            await asyncio.wait_for(ws.send("PING"), FRAME_TIMEOUT)

    async def session(self, ws, on_message, on_status, reconcile):
        tasks = [
            asyncio.create_task(self._consume(ws, on_message, on_status, reconcile),
                                name="coordinated_ws_receive"),
            asyncio.create_task(self._keepalive(ws), name="coordinated_ws_keepalive"),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            errors = []
            for task in tasks:
                if task.done():
                    error = asyncio.CancelledError() if task.cancelled() else task.exception()
                    if error is not None:
                        errors.append(error)
            # A simultaneous keepalive timeout must not hide a fatal receive,
            # validation or application failure and turn it into a reconnect.
            for error in errors:
                if not isinstance(error, (ConnectionClosed, TimeoutError, _Reconnect)):
                    raise error
            if errors:
                raise errors[0]
            raise _Reconnect("WS_WORKER_EXITED")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self, on_message, on_status, reconcile):
        try:
            return await self._run(on_message, on_status, reconcile)
        except OSError:
            # Filesystem/coordinator errors are fatal, never reconnect/re-auth.
            raise CoordinationError("WS_COORDINATION_IO_FAILED") from None

    async def _run(self, on_message, on_status, reconcile):
        if any(not callable(callback) for callback in (on_message, on_status, reconcile)):
            raise CoordinationError("WS_INVALID_CALLBACKS")
        # No token issuance while another local cooperating WS owner exists.
        with self.http.coordinator.stream_slot():
            attempts = 0
            try:
                while True:
                    try:
                        await _callback(on_status, "RECONNECTING")
                        async with self.connection() as ws:
                            async def connected(status):
                                nonlocal attempts
                                await _callback(on_status, status)
                                if status == "CONNECTED":
                                    attempts = 0
                            try:
                                await self.session(ws, on_message, connected, reconcile)
                            finally:
                                await _disconnected(on_status)
                    except asyncio.CancelledError:
                        raise
                    except (ConnectionClosed, TimeoutError, _Reconnect,
                            HandshakeTokenRejected, CoordinationDeadline):
                        await _callback(on_status, "DISCONNECTED")
                        attempts += 1
                        # Deterministic cap; independently jittered so multiple
                        # applications recovering do not all hit the same instant.
                        await asyncio.sleep(min(30, 2 ** min(attempts - 1, 5)) + random.random())
            finally:
                await _disconnected(on_status)
