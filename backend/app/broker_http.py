"""Explicit shared HTTP transport; no environment switch or service activation.

Routing follows Toss OpenAPI 1.2.24, inspected 2026-10-27:
https://openapi.tossinvest.com/openapi-docs/latest/openapi.json
This is a migration component, not a complete multi-process/WS deployment.
Every cooperating client must use the same root, boot ID and rate policy.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from backend.app.broker_coordination import (
    BrokerCoordinator,
    CoordinationError,
    coordination_policy_identity,
    credential_fingerprint,
)

# Conservative one request/second per group, plus global 2.5 requests/second.
# Broker response headers may impose longer cooldowns.
_READS = {
    "orderbook": "MARKET_DATA", "prices": "MARKET_DATA", "trades": "MARKET_DATA",
    "price-limits": "MARKET_DATA", "candles": "MARKET_DATA_CHART",
    "stocks": "STOCK", "stocks/all": "STOCK_ALL",
    "exchange-rate": "MARKET_INFO", "market-calendar/KR": "MARKET_INFO",
    "market-calendar/US": "MARKET_INFO", "rankings": "RANKING",
    "market-indicators/prices": "MARKET_INDICATOR",
    "accounts": "ACCOUNT", "holdings": "ASSET", "orders": "ORDER_HISTORY",
    "buying-power": "ORDER_INFO", "sellable-quantity": "ORDER_INFO",
    "commissions": "ORDER_INFO",
}
_DYNAMIC_READS = (
    (r"stocks/[^/]+/warnings", "STOCK"),
    (r"stocks/[^/]+/(investor-trading|program-trades|short-selling|credit-trades|securities-lending)",
     "STOCK_TRADING_TREND"),
    (r"market-indicators/[^/]+/candles", "MARKET_INDICATOR_CHART"),
    (r"market-indicators/[^/]+/investor-trading", "MARKET_INDICATOR"),
    (r"orders/[^/]+", "ORDER_HISTORY"),
)
_WRITES = (r"orders", r"orders/[^/]+/(cancel|modify)")
GROUP_INTERVALS = dict.fromkeys(
    {"AUTH", "ORDER", *_READS.values(), *(group for _, group in _DYNAMIC_READS)}, 1.0)
GLOBAL_INTERVAL = 0.4
REFRESH_MARGIN = 60.0


def routing_revision():
    """Routing changes must not silently join a guardian running older buckets."""
    try:
        raw = json.dumps({"schema": 1, "reads": _READS, "dynamic_reads": _DYNAMIC_READS,
                          "writes": _WRITES}, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode()
    except (TypeError, ValueError):
        raise CoordinationError("INVALID_HTTP_ROUTING_POLICY") from None
    return "toss-http-v2:" + hashlib.sha256(raw).hexdigest()


def shared_policy_identity():
    """Derive from current constants, including explicitly injected test policies."""
    return coordination_policy_identity(
        GROUP_INTERVALS, GLOBAL_INTERVAL, REFRESH_MARGIN, protocol_revision=routing_revision())


@dataclass(frozen=True)
class HTTPPolicy:
    root: Path
    boot_id: str
    priority: str = "foreground"
    request_timeout: float = 2.0
    read_only: bool = False

    def __post_init__(self):
        if (type(self.read_only) is not bool
                or self.priority not in {"foreground", "background"}
                or type(self.request_timeout) not in (int, float)
                or not math.isfinite(self.request_timeout)
                or not 0 < self.request_timeout <= (2 if self.priority == "background" else 10)):
            raise CoordinationError("INVALID_HTTP_COORDINATION_POLICY")


def rate_group(request):
    url = request.url
    # Reject ambiguous encoded path separators and normalization tricks.
    if (url.scheme != "https" or url.host != "openapi.tossinvest.com"
            or url.port not in (None, 443) or url.userinfo or url.fragment
            or b"%" in url.raw_path.split(b"?", 1)[0]
            or not url.path.startswith("/api/v1/")):
        raise CoordinationError("BROKER_REQUEST_NOT_ALLOWED")
    path = url.path.removeprefix("/api/v1/")
    if request.method == "GET":
        if path in _READS:
            return _READS[path]
        for pattern, group in _DYNAMIC_READS:
            if re.fullmatch(pattern, path):
                return group
    if request.method == "POST" and any(re.fullmatch(pattern, path) for pattern in _WRITES):
        return "ORDER"
    # Conditional writes, DELETE and new endpoints need an explicit migration.
    raise CoordinationError("UNSUPPORTED_COORDINATED_ENDPOINT")


class BrokerHTTP(httpx.AsyncBaseTransport):
    def __init__(self, policy, *, client_id, client_secret, transport=None):
        if not isinstance(policy, HTTPPolicy):
            raise CoordinationError("INVALID_HTTP_COORDINATION_POLICY")
        fingerprint = credential_fingerprint(client_id, client_secret)
        self.policy = policy
        self._closed = False
        # No auth request goes through an AsyncClient, redirects or retry layer.
        # An injected transport must likewise be non-retrying.
        self._raw = transport
        self._form = {"grant_type": "client_credentials",
                      "client_id": client_id, "client_secret": client_secret}
        self.coordinator = BrokerCoordinator(
            policy.root, fingerprint=fingerprint, boot_id=policy.boot_id,
            issuer=self._issue, group_intervals=GROUP_INTERVALS,
            global_interval=GLOBAL_INTERVAL, refresh_margin=REFRESH_MARGIN,
            protocol_revision=routing_revision())

    def _transport(self):
        if self._closed:
            raise CoordinationError("COORDINATED_TRANSPORT_CLOSED")
        if self._raw is None:
            self._raw = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        return self._raw

    def deadline(self):
        return time.monotonic() + self.policy.request_timeout

    async def _issue(self):
        request = httpx.Request(
            "POST", "https://openapi.tossinvest.com/oauth2/token", data=self._form,
            extensions={"timeout": dict.fromkeys(("connect", "read", "write", "pool"),
                                                self.policy.request_timeout)})
        return await self._transport().handle_async_request(request)

    async def token(self):
        if self._closed:
            raise CoordinationError("COORDINATED_TRANSPORT_CLOSED")
        return await self.coordinator.get_token(
            deadline=self.deadline(), priority=self.policy.priority)

    def foreground_operation(self, *, deadline):
        if self._closed or self.policy.priority != "foreground":
            raise CoordinationError("FOREGROUND_OPERATION_NOT_ALLOWED")
        return self.coordinator.foreground_operation(deadline=deadline)

    @staticmethod
    def _request_snapshot(request):
        group = rate_group(request)  # Reject unknown destinations before auth.
        if (request.headers.get_list("host") not in (
                ["openapi.tossinvest.com"], ["openapi.tossinvest.com:443"])
                or set(request.extensions) - {
                    "timeout", "broker_before_send", "broker_deadline",
                    "broker_dispatched", "broker_token_generation"}):
            raise CoordinationError("BROKER_REQUEST_OVERRIDE_NOT_ALLOWED")
        try:
            body = request.content
        except httpx.RequestNotRead:
            raise CoordinationError("BROKER_BUFFERED_REQUEST_REQUIRED") from None
        headers = tuple((key, value) for key, value in request.headers.raw if key.lower() != b"authorization")
        return group, request.method, str(request.url), headers, body, request.stream

    async def handle_async_request(self, request):
        if self._closed:
            raise CoordinationError("COORDINATED_TRANSPORT_CLOSED")
        # A PAPER session cannot dispatch a write, acquire a token for one, or
        # mark one ambiguous. Internal token issuance uses _issue directly.
        if self.policy.read_only and request.method != "GET":
            raise CoordinationError("PAPER_BROKER_WRITE_BLOCKED")
        if request.extensions.get("broker_dispatched"):
            raise CoordinationError("BROKER_REQUEST_ALREADY_DISPATCHED")
        expected = self._request_snapshot(request)
        group = expected[0]
        deadline = request.extensions.get("broker_deadline", self.deadline())
        if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= 0:
            raise CoordinationError("INVALID_DEADLINE")
        deadline = min(deadline, self.deadline())
        gate = request.extensions.get("broker_before_send")

        async def checked_send(outgoing):
            # Auth/rate waits and the synchronous gate can expose a mutable
            # Request to other code. Check again after the gate, before raw I/O.
            if self._request_snapshot(outgoing) != expected:
                raise CoordinationError("BROKER_REQUEST_CHANGED_BEFORE_DISPATCH")
            return await self._transport().handle_async_request(outgoing)

        return await self.coordinator.send_once(
            request, checked_send, group=group,
            deadline=deadline, priority=self.policy.priority, before_send=gate)

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._raw is not None:
                await self._raw.aclose()
        finally:
            self.coordinator.close()
            self._form.clear()
