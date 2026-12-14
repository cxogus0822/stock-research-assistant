"""Explicit market-body capture: synthetic cached token and MockTransport only."""
import hashlib
import json
import time
from datetime import datetime, timedelta

import httpx
import pytest

import backend.app.toss as toss_module
from backend.app.config import Settings
from backend.app.domain import iso, timestamp
from backend.app.toss import BrokerError, TossClient
from tests.test_broker_http import clients as clients

NOW = timestamp("2026-10-27T14:00:00+00:00")
BEFORE = "2026-10-27T13:59:00+00:00"
RAW = b' {\n "result": { "candles": [], "nextBefore": "opaque-do-not-follow" }\n}\n'


@pytest.fixture
def capture_client(monkeypatch):
    opened = []

    def make(raw=RAW, *, status=200, reverse_clock=False):
        requests, clock = [], [NOW]
        monkeypatch.setattr(toss_module, "utcnow", lambda: clock[0])

        async def no_wait(_):
            pass

        monkeypatch.setattr(toss_module.asyncio, "sleep", no_wait)

        def handler(request):
            assert request.method == "GET" and request.url.path == "/api/v1/candles"
            assert request.url.host == "openapi.tossinvest.com"
            assert "x-tossinvest-account" not in request.headers
            requests.append(request)
            clock[0] += timedelta(seconds=-1 if reverse_clock else 1)
            return httpx.Response(status, content=raw, headers={"x-private-token": "synthetic-header-secret"})

        config = Settings(_env_file=None, toss_client_id="synthetic-id", toss_client_secret="synthetic-secret",
                          toss_account_seq="synthetic-account")
        client = TossClient(config, transport=httpx.MockTransport(handler))
        client._token, client._expires = "synthetic-cached-token", time.monotonic() + 3600
        opened.append(client)
        return client, requests, clock

    yield make
    assert all(client.http.is_closed for client in opened)


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol,interval", [("SOXL", "1m"), ("TQQQ", "1d")])
async def test_explicit_capture_is_exact_single_public_unadjusted_page(capture_client, symbol, interval):
    client, requests, _ = capture_client()
    try:
        captured = await client.candle_capture(symbol, interval, "2026-10-27T09:59:00-04:00", count=7)
    finally:
        await client.close()
    assert len(requests) == 1
    assert captured == {
        "schema_version": 1,
        "request": {"method": "GET", "origin": "https://openapi.tossinvest.com", "path": "/api/v1/candles",
                    "query": {"symbol": symbol, "interval": interval, "count": "7",
                              "adjusted": "false", "before": BEFORE}},
        "response": {"status": 200, "received_at": iso(NOW + timedelta(seconds=1)),
                     "payload_sha256": hashlib.sha256(RAW).hexdigest(), "body_size": len(RAW)},
        "raw": RAW,
    }
    assert dict(requests[0].url.params) == {k: str(v) for k, v in captured["request"]["query"].items()}
    metadata = json.dumps({k: v for k, v in captured.items() if k != "raw"})
    assert all(private not in metadata for private in (
        "synthetic-id", "synthetic-secret", "synthetic-account", "synthetic-cached-token", "synthetic-header-secret",
        "opaque-do-not-follow"))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"symbol": "AAPL"}, {"symbol": "soxl"}, {"symbol": "SOXL&account=secret"}, {"symbol": None},
    {"interval": "5m"}, {"interval": None}, {"before": "opaque-cursor"},
    {"before": "2026-10-27T13:59:00"}, {"before": datetime(2026, 10, 27, 13, 59)},
    {"before": "2026-10-27T14:00:01+00:00"}, {"before": None},
    {"count": True}, {"count": 0}, {"count": 201}, {"count": 1.0}, {"count": "1"},
])
async def test_invalid_capture_request_fails_before_token_or_io(capture_client, monkeypatch, change):
    client, requests, _ = capture_client()

    async def forbidden_token():
        pytest.fail("Invalid capture attempted authentication")

    monkeypatch.setattr(client, "token", forbidden_token)
    try:
        with pytest.raises(BrokerError, match="^CANDLE_CAPTURE_REQUEST_INVALID$"):
            await client.candle_capture(**{"symbol": "SOXL", "interval": "1m", "before": BEFORE, **change})
        assert requests == []
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"path": "accounts"}, {"path": "holdings"}, {"path": "candles?account=secret"},
    {"account": True}, {"account": 0}, {"with_receipt": False}, {"with_receipt": 1},
    {"with_raw": 1}, {"with_raw": 0}, {"with_raw": "true"}, {"with_raw": None},
])
async def test_raw_mode_cannot_be_reused_for_private_or_ambiguous_requests(capture_client, monkeypatch, options):
    client, requests, _ = capture_client()

    async def forbidden_token():
        pytest.fail("Rejected raw capture attempted authentication")

    monkeypatch.setattr(client, "token", forbidden_token)
    try:
        with pytest.raises(BrokerError, match="^CANDLE_RAW_CAPTURE_NOT_ALLOWED$"):
            await client._get_result(**{"path": "candles", "account": False,
                                       "with_receipt": True, "with_raw": True, **options})
        assert requests == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_raw_get_result_returns_original_bytes_and_receipt_before_strict_parsing(capture_client, monkeypatch):
    client, _, clock = capture_client()
    original = TossClient._raw_candle_result

    def delayed(raw, params):
        clock[0] += timedelta(minutes=5)
        return original(raw, params)

    monkeypatch.setattr(TossClient, "_raw_candle_result", staticmethod(delayed))
    try:
        result, receipt, raw = await client._get_result("candles", with_receipt=True, with_raw=True)
    finally:
        await client.close()
    assert result == {"candles": [], "nextBefore": "opaque-do-not-follow"}
    assert raw == RAW
    assert receipt == {"received_at": iso(NOW + timedelta(seconds=1)),
                       "payload_sha256": hashlib.sha256(RAW).hexdigest()}
    assert clock[0] > timestamp(receipt["received_at"])


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    b'{"result":{"candles":[]},"result":{"candles":[]}}',
    b'{"result":{"candles":[],"extra":{"x":1,"x":2}}}',
    b'{"result":{"candles":[],"extra":NaN}}', b'{"result":{"candles":[],"extra":Infinity}}',
    b'{"result":{"candles":[],"extra":1e999}}', b'{"result":{"candles":{}}}',
    b'{"result":[]}', b'[]', b'{"result":{"candles":[]},"error":{"message":"synthetic-secret"}}',
    b'{"result":{"candles":[]},"success":false}', b'not json', b'{"result":{"candles":[{},{}]}}',
    b"\xff", '{"result":{"candles":[]}}'.encode("utf-16"),
    '{"result":{"candles":[]}}'.encode("utf-32"),
])
async def test_capture_rejects_ambiguous_nonfinite_or_invalid_envelope(capture_client, raw):
    client, requests, _ = capture_client(raw)
    try:
        with pytest.raises(BrokerError, match="^CANDLE_CAPTURE_RESPONSE_INVALID$"):
            await client.candle_capture("SOXL", "1m", BEFORE, count=1)
        assert len(requests) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_capture_response_limit_is_exactly_twenty_mebibytes(capture_client, overflow):
    limit = 20 * 1024 * 1024
    assert toss_module.MAX_CANDLE_CAPTURE_BYTES == limit
    raw = RAW + b" " * (limit - len(RAW) + int(overflow))
    client, _, _ = capture_client(raw)
    try:
        if overflow:
            with pytest.raises(BrokerError, match="^CANDLE_CAPTURE_RESPONSE_TOO_LARGE$"):
                await client.candle_capture("SOXL", "1m", BEFORE)
        else:
            capture = await client.candle_capture("SOXL", "1m", BEFORE)
            assert capture["raw"] == raw and capture["response"]["body_size"] == limit
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["base_origin", "base_path", "default_query", "redirects"])
async def test_capture_does_not_label_changed_client_destination_as_official(capture_client, monkeypatch, change):
    client, requests, _ = capture_client()
    if change == "base_origin":
        client.http.base_url = "https://example.invalid"
    elif change == "base_path":
        client.http.base_url = "https://openapi.tossinvest.com/other"
    elif change == "default_query":
        client.http.params = {"private": "synthetic-secret"}
    else:
        client.http.follow_redirects = True

    async def forbidden_token():
        pytest.fail("Destination drift attempted authentication")

    monkeypatch.setattr(client, "token", forbidden_token)
    try:
        with pytest.raises(BrokerError, match="^CANDLE_CAPTURE_REQUEST_IDENTITY_INVALID$"):
            await client.candle_capture("SOXL", "1m", BEFORE)
        assert requests == []
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["method", "origin", "path", "query"])
async def test_capture_verifies_actual_response_request_identity(capture_client, monkeypatch, change):
    client, _, _ = capture_client()
    original = client.http.get

    async def changed(*args, **kwargs):
        response = await original(*args, **kwargs)
        request = response.request
        url = request.url
        if change == "origin":
            url = url.copy_with(host="example.invalid")
        elif change == "path":
            url = url.copy_with(path="/api/v1/accounts")
        elif change == "query":
            url = url.copy_set_param("adjusted", "true")
        response.request = httpx.Request("POST" if change == "method" else "GET", url)
        return response

    monkeypatch.setattr(client.http, "get", changed)
    try:
        with pytest.raises(BrokerError, match="^CANDLE_CAPTURE_RESPONSE_IDENTITY_INVALID$"):
            await client.candle_capture("SOXL", "1m", BEFORE)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_capture_rejects_regressing_actual_receipt(capture_client):
    client, _, _ = capture_client(reverse_clock=True)
    try:
        with pytest.raises(BrokerError, match="^CANDLE_CAPTURE_RECEIPT_INVALID$"):
            await client.candle_capture("SOXL", "1m", BEFORE)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_shared_capture_uses_buffered_receipt_and_original_body_without_local_restamping(
        clients, monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "synthetic-shared-token", "expires_in": 3600})
        assert request.method == "GET" and request.url.path == "/api/v1/candles"
        assert "x-tossinvest-account" not in request.headers
        return httpx.Response(200, content=RAW)

    client = clients(handler)
    monkeypatch.setattr(toss_module, "utcnow", lambda: pytest.fail("Shared response receipt was restamped"))
    try:
        result, receipt, raw = await client._get_result(
            "candles", {"symbol": "SOXL", "interval": "1m", "count": 200,
                        "adjusted": "false", "before": BEFORE}, with_receipt=True, with_raw=True)
        assert raw == RAW
        assert result["candles"] == []
        assert receipt["payload_sha256"] == hashlib.sha256(RAW).hexdigest()
        assert timestamp(receipt["received_at"]).utcoffset() == timedelta(0)
        assert [request.url.path for request in requests] == ["/oauth2/token", "/api/v1/candles"]
    finally:
        await client.close()
