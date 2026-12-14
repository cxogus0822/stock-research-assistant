"""A mistakenly armed live adapter still cannot send orders from a paper client."""

import httpx
import pytest

from backend.app.config import Settings
from backend.app.domain import iso, utcnow
from backend.app.engine import TradingEngine
from backend.app.live_broker import TossExecution, WriteRejected
from backend.app.paper_broker_transport import PaperBrokerTransport
from backend.app.storage import Store


@pytest.mark.parametrize("method,url", [
    ("POST", "https://openapi.tossinvest.com/api/v1/orders"),
    ("POST", "https://openapi.tossinvest.com/api/v1/orders/123/cancel"),
    ("DELETE", "https://openapi.tossinvest.com/api/v1/orders/123"),
    ("PATCH", "https://openapi.tossinvest.com/api/v1/orders/123"),
    ("GET", "http://openapi.tossinvest.com/api/v1/accounts"),
    ("GET", "https://other.invalid/api/v1/accounts"),
    ("GET", "https://openapi.tossinvest.com:444/api/v1/accounts"),
    ("GET", "https://user@openapi.tossinvest.com/api/v1/accounts"),
    ("POST", "https://openapi.tossinvest.com/oauth2/token?unexpected=1"),
])
async def test_disallowed_requests_never_reach_transport(method, url):
    observed = []
    transport = PaperBrokerTransport(httpx.MockTransport(lambda request: observed.append(request)))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(WriteRejected, match="PAPER_BROKER_WRITE_BLOCKED"):
            await client.request(method, url)
    assert observed == []


async def test_engine_read_and_auth_work_but_even_authorized_order_cannot_leave():
    observed = []

    def response(request):
        observed.append((request.method, request.url.path))
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 3600})
        return httpx.Response(200, json={"result": []})

    config = Settings(_env_file=None, data_source="toss", toss_client_id="test-client",
                      toss_client_secret="test-secret", toss_account_seq="test-account")
    transport = PaperBrokerTransport(httpx.MockTransport(response))
    engine = TradingEngine(config, Store("sqlite:///:memory:"), broker_transport=transport)
    try:
        assert await engine.client.accounts() == []
        adapter = TossExecution(engine.client, lambda intent, action: True)
        with pytest.raises(WriteRejected, match="PAPER_BROKER_WRITE_BLOCKED"):
            await adapter.submit(dict(symbol="SOXL", side="BUY", quantity=1,
                                      limit_price=42, client_order_id="test-paper-only"))
        with pytest.raises(WriteRejected, match="PAPER_BROKER_WRITE_BLOCKED"):
            await adapter.cancel(dict(broker_order_id="test-cancel"))
        assert observed == [("POST", "/oauth2/token"), ("GET", "/api/v1/accounts")]
    finally:
        await engine.client.close()


async def test_paper_only_engine_has_no_executor_and_rejects_live_commands():
    observed = []
    config = Settings.model_construct(data_source="toss")
    db = Store("sqlite:///:memory:")
    engine = TradingEngine(config, db, paper_only=True,
                           broker_transport=httpx.MockTransport(lambda r: observed.append(r)))
    try:
        assert not hasattr(engine.live, "executor") and engine.live.s["armed"] is False
        for action in ("live_arm", "live_resume", "live_cancel", "live_order"):
            db.enqueue(action, {"action": action})
            engine.command({"id": action, "created": iso(utcnow()), "payload": {"action": action}})
            assert db.command(action)["status"] == "FAILED"
            assert db.command(action)["result"] == "PAPER_ONLY_LIVE_DISABLED"
        async with engine.client.http as client:
            with pytest.raises(WriteRejected, match="PAPER_BROKER_WRITE_BLOCKED"):
                await client.post("/api/v1/orders", json={})
        assert observed == [] and engine.live.s["armed"] is False
    finally:
        await engine.client.close()
        db.engine.dispose()


def test_paper_only_refuses_a_preexisting_live_ledger():
    from backend.app.paper_broker_transport import PaperOnlyLive

    db = Store("sqlite:///:memory:")
    db.record("live_state", "main", {"armed": False, "orders": []})
    with pytest.raises(ValueError, match="PAPER_ONLY_REQUIRES_SEPARATE_LEDGER"):
        PaperOnlyLive(db)
    db.engine.dispose()
