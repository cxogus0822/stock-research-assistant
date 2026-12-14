import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.engine import TradingEngine
from backend.app.main import create_app, public_state
from backend.app.toss import BrokerError, TossClient, TossStream

HEADERS = {"origin": "http://127.0.0.1:3000", "x-terminal-client": "local"}


async def test_auth_cached_form_and_account_header():
    requests = []

    def handler(r):
        requests.append(r)
        if r.url.path == "/oauth2/token":
            assert r.headers["content-type"].startswith("application/x-www-form-urlencoded")
            assert b"client_id=test-id" in r.content and b"client_secret=test-secret" in r.content
            return httpx.Response(200, json={"access_token": "token", "expires_in": 86400})
        if r.url.path.endswith("holdings"):
            assert r.headers["x-tossinvest-account"] == "3"
        return httpx.Response(200, json={"result": []})

    c = Settings(
        _env_file=None, toss_client_id="test-id", toss_client_secret="test-secret", toss_account_seq="3"
    )
    client = TossClient(c, httpx.MockTransport(handler))
    await client.prices()
    await client.holdings()
    assert sum(r.url.path == "/oauth2/token" for r in requests) == 1
    assert all(r.method in ("GET", "POST") for r in requests)
    with pytest.raises(BrokerError, match="LIVE_DISABLED"):
        await client.submit({})
    assert len(requests) == 3
    await client.close()


async def test_429_respects_retry_after(monkeypatch):
    calls = 0
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr("backend.app.toss.asyncio.sleep", sleep)

    def handler(r):
        nonlocal calls
        if r.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 86400})
        calls += 1
        return (
            httpx.Response(429, headers={"Retry-After": "3"})
            if calls == 1
            else httpx.Response(200, json={"result": []})
        )

    c = Settings(_env_file=None, toss_client_id="x", toss_client_secret="y")
    client = TossClient(c, httpx.MockTransport(handler))
    assert await client.prices() == []
    assert calls == 2 and any(d >= 3 for d in delays)
    await client.close()


async def test_read_timeout_bounded_retries(monkeypatch):
    calls = 0

    async def sleep(_):
        pass

    monkeypatch.setattr("backend.app.toss.asyncio.sleep", sleep)

    def handler(r):
        nonlocal calls
        if r.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 86400})
        calls += 1
        raise httpx.ReadTimeout("timeout")

    c = Settings(_env_file=None, toss_client_id="x", toss_client_secret="y")
    client = TossClient(c, httpx.MockTransport(handler))
    with pytest.raises(BrokerError, match="API_TIMEOUT"):
        await client.prices()
    assert calls == 4
    await client.close()


async def test_websocket_reconnect_requires_reconciliation(monkeypatch):
    statuses = []
    reconciliations = []
    sent = []

    class Fake:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, value):
            sent.append(json.loads(value))

        async def recv(self):
            return json.dumps({"type": "subscriptions", "rejected": []})

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise ConnectionError("lost")

    monkeypatch.setattr("backend.app.toss.connect", lambda *a, **kw: Fake())

    async def token():
        return "test"

    async def status(value):
        statuses.append(value)
        if statuses.count("CONNECTED") == 2:
            raise asyncio.CancelledError()

    async def reconcile():
        reconciliations.append("done")

    async def message(_):
        pass

    async def sleep(_):
        pass

    monkeypatch.setattr("backend.app.toss.asyncio.sleep", sleep)
    client = TossClient(Settings(_env_file=None))
    client.token = token
    with pytest.raises(asyncio.CancelledError):
        await TossStream(client).run(message, status, reconcile)
    assert statuses == ["RECONNECTING", "CONNECTED", "DISCONNECTED", "RECONNECTING", "CONNECTED"]
    assert len(reconciliations) == 2 and sent[0][0]["type"] == "trade:us"
    await client.close()


def test_api_controls_security_confirmation_and_persistence(config, store):
    config.database_url = str(store.engine.url)
    engine = TradingEngine(config, store)
    engine.persist()
    app = create_app(config)
    with TestClient(app) as client:
        assert client.post("/api/control", json={"action": "pause"}).status_code == 403
        assert (
            client.post(
                "/api/control",
                headers={**HEADERS, "origin": "https://evil.example"},
                json={"action": "pause"},
            ).status_code
            == 403
        )
        assert client.post("/api/control", headers=HEADERS, json={"action": "kill"}).status_code == 422
        r = client.post(
            "/api/control",
            headers=HEADERS,
            json={"action": "kill", "level": 2, "confirmation": "CONFIRM", "id": "stable-command"},
        )
        assert r.status_code == 202
        for cmd in store.pending():
            engine.command(cmd)
        assert client.get("/api/control/stable-command").json()["status"] == "APPLIED"
        assert client.get("/api/state").json()["kill_level"] == 2
        # Duplicate control must not reset or reexecute the action.
        assert (
            client.post(
                "/api/control",
                headers=HEADERS,
                json={"action": "kill", "level": 2, "confirmation": "CONFIRM", "id": "stable-command"},
            ).status_code
            == 202
        )
        assert store.pending() == []
        assert (
            client.post(
                "/api/control", headers=HEADERS, json={"action": "pause", "id": "stable-command"}
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/control",
                headers=HEADERS,
                json={"action": "kill", "level": 3, "confirmation": "CONFIRM"},
            ).status_code
            == 403
        )


def test_api_engine_offline_and_no_credentials(config, store):
    engine = TradingEngine(config, store)
    engine.persist()
    saved = store.load()
    saved["heartbeat"] = "2020-01-01T00:00:00+00:00"
    store.save(saved)
    s = public_state(store)
    assert not s["engine_online"] and s["last_block"] == "ENGINE_OFFLINE"
    assert "toss_client_secret" not in json.dumps(s) and "toss_account_seq" not in json.dumps(s)


def test_restart_command_atomic(config, store):
    engine = TradingEngine(config, store)
    store.enqueue("pause", {"action": "pause"})
    engine.command(store.pending()[0])
    after = TradingEngine(config, store)
    assert after.s["paused"] and store.pending() == []


def test_light_heartbeat_does_not_change_durable_account(config, store):
    from sqlalchemy import text

    from backend.app.domain import iso, utcnow

    engine = TradingEngine(config, store)
    engine.persist()
    with store.engine.connect() as c:
        original = c.execute(text("SELECT payload FROM state WHERE id=1")).scalar()
    engine.s["heartbeat"] = iso(utcnow())
    engine.s["quotes"] = {"SOXL": {"price": 42}}
    store.touch(engine.s)
    with store.engine.connect() as c:
        assert c.execute(text("SELECT payload FROM state WHERE id=1")).scalar() == original
    assert store.load()["quotes"]["SOXL"]["price"] == 42
    assert store.load()["cash"] == config.initial_capital
    engine.persist()
    with store.engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM worker_health")).scalar() == 0


def test_expired_command_cannot_restart_engine(config, store):
    from sqlalchemy import text

    engine = TradingEngine(config, store)
    engine.s["running"] = False
    store.enqueue("start", {"action": "start"})
    with store.engine.begin() as c:
        c.execute(text("UPDATE commands SET created='2020-01-01T00:00:00+00:00'"))
    engine.command(store.pending()[0])
    assert not engine.s["running"]
    assert store.command("start")["status"] == "FAILED"
