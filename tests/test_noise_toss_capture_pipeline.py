"""The actual opt-in client output feeds the offline parser without adapters."""
import time
from datetime import timedelta

import httpx
import pytest

import backend.app.toss as toss_module
from backend.app.config import Settings
from backend.app.domain import iso
from backend.app.market import calendar
from backend.app.noise_toss_parser import parse_toss_capture
from backend.app.toss import TossClient
from tests.test_noise_toss_parser import capture_fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("interval,partial", [("1m", False), ("1d", False), ("1d", True)])
async def test_mock_public_capture_is_consumed_directly_with_endstamp_and_decimal_contract(monkeypatch, interval, partial):
    expected, as_of = capture_fixture(interval=interval)
    if partial:
        as_of = calendar().session_open("2026-08-03").to_pydatetime() + timedelta(minutes=30)
        expected["request"]["query"]["before"] = iso(as_of - timedelta(minutes=1))
        expected["response"]["received_at"] = iso(as_of)
    monkeypatch.setattr(toss_module, "utcnow", lambda: as_of)
    requests = []

    def handler(request):
        # A synthetic cached token means even authentication is absent here.
        assert request.method == "GET" and request.url.path == "/api/v1/candles"
        assert request.url.host == "openapi.tossinvest.com"
        assert "x-tossinvest-account" not in request.headers
        requests.append(request)
        return httpx.Response(200, content=expected["raw"])

    config = Settings(_env_file=None, dry_run=True, data_source="toss",
                      toss_client_id="synthetic-id", toss_client_secret="synthetic-secret")
    client = TossClient(config, transport=httpx.MockTransport(handler))
    client._token = "synthetic-cached-token"
    client._expires = time.monotonic() + 3600
    try:
        captured = await client.candle_capture("SOXL", interval, expected["request"]["query"]["before"], count=23)
    finally:
        await client.close()
    assert len(requests) == 1 and client.http.is_closed
    assert captured["raw"] == expected["raw"]
    assert captured["request"]["query"] == dict(requests[0].url.params)
    assert captured["request"]["query"]["count"] == "23"
    assert captured["request"]["query"]["adjusted"] == "false"
    parsed = parse_toss_capture(captured, as_of=as_of)
    reference = parse_toss_capture(expected, as_of=as_of)
    assert parsed["rows"] == reference["rows"]
    assert parsed["price_basis"] == "unadjusted_usd"
    assert parsed["runtime_eligible"] is False
    assert parsed["reason"] == "CORPORATE_ACTIONS_AND_PAGINATION_REQUIRED"
    assert parsed["capture_metadata"]["request"] == captured["request"]
    if partial:
        assert parsed["rows"] == []
        assert parsed["exclusions"][0]["reason"] == "DAILY_NOT_FINALIZED"
