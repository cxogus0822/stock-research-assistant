"""Authentication failures are actionable without duplicate Discord messages."""

import json
import sys
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from backend.app.briefing_auth_alert import auth_failure, pending_auth_alert, send_auth_alert
from backend.app.discord_commands import read_json, write_private_json


def connection():
    return {"schedule_enabled": True, "send_enabled": True,
            "us_schedule_enabled": True, "us_send_enabled": True,
            "live_trading_enabled": False, "channel_id": "123",
            "us_channel_id": "789", "guild_id": "456", "bot_token": "test"}


def test_only_auth_errors_trigger_alert():
    blocked = ValueError("AI_RETRY_DEFERRED")
    blocked.blocking_error_code = "AI_AUTH_REQUIRED"
    assert auth_failure(ValueError("AI_AUTH_REQUIRED"))
    assert auth_failure(blocked)
    assert not auth_failure(ValueError("API_TIMEOUT_OR_NETWORK"))


@pytest.mark.asyncio
@pytest.mark.parametrize("market,channel", [("KR", "123"), ("US", "789")])
async def test_alert_targets_market_channel_once(tmp_path, monkeypatch, market, channel):
    import backend.app.briefing_auth_alert as alert

    monkeypatch.setattr(alert, "load_connection", lambda _: connection())
    posted = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"guild_id": "456", "type": 0})
        body = json.loads(request.content)
        posted.append((request.url.path, body))
        return httpx.Response(200, json={"id": "1", "channel_id": channel})

    client = httpx.AsyncClient
    monkeypatch.setattr(alert.httpx, "AsyncClient", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handler)))
    day = tmp_path / "2026-12-03"
    assert await send_auth_alert(tmp_path, day, market) == "SENT"
    assert await send_auth_alert(tmp_path, day, market) == "ALREADY_RESERVED"
    assert len(posted) == 1
    assert posted[0][0].endswith(f"channels/{channel}/messages")
    assert "로그인을 다시" in posted[0][1]["content"]
    assert posted[0][1]["allowed_mentions"] == {"parse": []}
    assert read_json(day / "delivery-auth-alert.json")["status"] == "SENT"


@pytest.mark.asyncio
async def test_disabled_schedule_sends_nothing(tmp_path, monkeypatch):
    import backend.app.briefing_auth_alert as alert

    cfg = connection()
    cfg["us_send_enabled"] = False
    monkeypatch.setattr(alert, "load_connection", lambda _: cfg)
    assert await send_auth_alert(tmp_path, tmp_path / "2026-12-03", "US") == "DISABLED"


@pytest.mark.asyncio
async def test_pending_alert_retries_after_temporary_network_failure(tmp_path, monkeypatch):
    import backend.app.briefing_auth_alert as alert

    write_private_json(tmp_path / "data/briefings/ai-health/retry-state.json",
                       {"error_code": "AI_AUTH_REQUIRED"})
    calls = []

    async def notify(*args):
        calls.append(True)
        if len(calls) == 1:
            raise httpx.ConnectError("offline")
        return "SENT"

    monkeypatch.setattr(alert, "send_auth_alert", notify)
    day = tmp_path / "2026-12-03"
    assert await pending_auth_alert(tmp_path, day, "KR") == "FAILED_ConnectError"
    assert await pending_auth_alert(tmp_path, day, "KR") == "SENT"
    assert len(calls) == 2


@pytest.mark.parametrize("module_name,action,market", [
    ("scripts.morning_briefing", "prepare", "KR"),
    ("scripts.us_briefing", "tick", "US"),
])
def test_auth_failure_from_scheduler_requests_early_alert(tmp_path, monkeypatch,
                                                          module_name, action, market):
    import importlib

    module = importlib.import_module(module_name)
    alert = AsyncMock(return_value="SENT")
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "send_auth_alert", alert)
    monkeypatch.setattr(module.broker_process, "run_cli", lambda _: (_ for _ in ()).throw(
        ValueError("AI_AUTH_REQUIRED")))
    if market == "KR":
        monkeypatch.setattr(module, "now_kst", lambda: datetime(2026, 12, 3, 5,
                                                                tzinfo=ZoneInfo("Asia/Seoul")))
    monkeypatch.setattr(sys, "argv", [module_name, action])
    assert module.main() == 1
    alert.assert_awaited_once()
    assert alert.await_args.args[2] == market
