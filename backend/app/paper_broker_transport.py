"""A transport capability boundary for an explicitly paper-only broker client."""

import os
import re

import httpx

from backend.app.domain import iso, timestamp, utcnow
from backend.app.live_broker import WriteRejected


def validate_borrowed_paper_client(client, config):
    """Check the complete read-only shared path before opening/writing a ledger."""
    from backend.app.broker_coordination import coordination_policy_identity, credential_fingerprint
    from backend.app.broker_http import BrokerHTTP, shared_policy_identity
    from backend.app.broker_runtime import BrokerRuntime
    from backend.app.toss import TossClient

    try:
        shared = client._coordinated_http
        runtime = getattr(client, "_broker_runtime", None)
        if (type(client) is not TossClient or client.c is not config
                or not isinstance(runtime, BrokerRuntime)
                or config.dry_run is not True or config.data_source != "toss"
                or type(shared) is not BrokerHTTP or shared._closed
                or shared.policy.priority != "background" or shared.policy.read_only is not True
                or type(shared._raw) is not PaperBrokerTransport or shared._raw._closed
                or type(client.http) is not httpx.AsyncClient or client.http.is_closed
                or client.http._transport is not shared or client.http._mounts
                or client.http.auth is not None or client.http.follow_redirects
                or any(client.http.event_hooks.values())
                or shared.coordinator.fingerprint != credential_fingerprint(
                    config.toss_client_id.get_secret_value(), config.toss_client_secret.get_secret_value())
                or shared.coordinator.policy != shared_policy_identity()
                or coordination_policy_identity(
                    shared.coordinator.intervals, shared.coordinator.global_interval,
                    shared.coordinator.refresh_margin,
                    protocol_revision=shared.coordinator.protocol_revision) != shared.coordinator.policy):
            raise ValueError
        runtime.validate_session(client, config)
        directory = os.fstat(shared.coordinator._fd)
        current = shared.policy.root.stat(follow_symlinks=False)
        if (directory.st_dev, directory.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError):
        raise ValueError("PAPER_BROKER_CLIENT_INVALID") from None


class PaperOnlyLive:
    """No executor, arming capability, account sync or background live worker."""

    def __init__(self, store, *, profile_id=None):
        # Only an explicitly named persistent PAPER profile may reuse its own
        # marker. An ordinary connection probe remains strictly single use.
        if profile_id is not None and (
            not isinstance(profile_id, str)
            or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile_id) is None
        ):
            raise ValueError("PAPER_PROFILE_ID_INVALID")
        states = store.records("live_state")
        if any(store.records(kind) for kind in ("live_orders", "broker_intents", "live_reviews")):
            raise ValueError("PAPER_ONLY_REQUIRES_SEPARATE_LEDGER")
        if states and (profile_id is None or len(states) != 1
                       or not self.valid_marker(states[0], profile_id)):
            raise ValueError("PAPER_ONLY_REQUIRES_SEPARATE_LEDGER")
        self.s = {"armed": False, "available": False, "paused": True,
                  "phase": "PAPER_ONLY", "orders": [], "heartbeat": iso(utcnow())}
        if profile_id is not None:
            self.s.update(schema_version=1, paper_profile_id=profile_id)
        self.store = store
        self.store.record("live_state", "main", self.s)

    @staticmethod
    def valid_marker(state, profile_id):
        expected = {"schema_version", "paper_profile_id", "armed", "available", "paused",
                    "phase", "orders", "heartbeat"}
        if not isinstance(state, dict) or set(state) != expected:
            return False
        if (type(state["schema_version"]) is not int or state["schema_version"] != 1
                or state["paper_profile_id"] != profile_id or state["armed"] is not False
                or state["available"] is not False or state["paused"] is not True
                or state["phase"] != "PAPER_ONLY" or state["orders"] != []):
            return False
        try:
            timestamp(state["heartbeat"])
            return True
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False

    def request_stop(self, reason="PAPER_ONLY_LIVE_DISABLED"):
        self.s.update(armed=False, paused=True, phase="PAPER_ONLY", heartbeat=iso(utcnow()))
        self.store.record("live_state", "main", self.s)


class PaperBrokerTransport(httpx.AsyncBaseTransport):
    """Permit official reads and token issuance; deny order writes before dispatch.

    The caller also needs legacy exclusion or a shared broker runtime. Used as
    BrokerHTTP's raw transport, it preserves the boundary below shared auth.
    """

    def __init__(self, transport=None):
        self.transport = (transport if transport is not None else
                          httpx.AsyncHTTPTransport(retries=0, trust_env=False))
        self._closed = False

    async def handle_async_request(self, request):
        if self._closed:
            raise WriteRejected("PAPER_BROKER_TRANSPORT_CLOSED")
        url = request.url
        trusted = (url.scheme == "https" and url.host == "openapi.tossinvest.com"
                   and url.port in (None, 443) and not url.userinfo)
        read = request.method == "GET" and url.path.startswith("/api/v1/")
        auth = request.method == "POST" and url.path == "/oauth2/token" and not url.query
        if not trusted or not (read or auth):
            raise WriteRejected("PAPER_BROKER_WRITE_BLOCKED")
        return await self.transport.handle_async_request(request)

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        await self.transport.aclose()
