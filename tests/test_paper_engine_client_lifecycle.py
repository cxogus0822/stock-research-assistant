"""Actual TradingEngine.run lifecycle; fake WS, fake ownership socket, memory DB."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

import backend.app.engine as engine_module
from backend.app.broker_http import HTTPPolicy
from backend.app.config import Settings
from backend.app.engine import TradingEngine
from backend.app.paper_broker_transport import PaperBrokerTransport, PaperOnlyLive
from backend.app.storage import Store
from backend.app.toss import BrokerError, TossClient
from tests.test_paper_shared_engine import UntouchedStore
from tests.test_paper_shared_engine import shared_paper as shared_paper


@pytest.mark.asyncio
async def test_standalone_coordinated_paper_client_without_runtime_lease_is_rejected_before_store(tmp_path):
    config = Settings(_env_file=None, data_source="toss", toss_client_id="synthetic-client",
                      toss_client_secret="synthetic-secret", toss_account_seq="synthetic-account")
    requests = []

    def no_requests(request):
        requests.append(request)
        pytest.fail("Rejecting an unleased PAPER client must not authenticate or send HTTP")

    client = TossClient(
        config,
        coordination=HTTPPolicy(tmp_path / "standalone", "11111111-1111-4111-8111-111111111111",
                                priority="background", read_only=True),
        transport=PaperBrokerTransport(httpx.MockTransport(no_requests)),
    )
    try:
        assert getattr(client, "_broker_runtime", None) is None
        assert client._coordinated_http.policy.read_only is True
        assert type(client._coordinated_http._raw) is PaperBrokerTransport
        with pytest.raises(ValueError, match="^PAPER_BROKER_CLIENT_INVALID$"):
            TradingEngine(config, UntouchedStore(), paper_only=True, broker_client=client)
        assert requests == [] and not client.http.is_closed
    finally:
        await client.close()


def forbid_live_engine(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("PAPER engine constructed a live executor")
    monkeypatch.setattr(engine_module, "LiveEngine", forbidden)


def fake_feeds(monkeypatch, engine):
    state = SimpleNamespace(started=asyncio.Event(), closing=asyncio.Event(),
                            release=asyncio.Event(), closed=asyncio.Event(), tasks=[])

    class FakeStream:
        def __init__(self, client):
            assert client is engine.client

        async def run(self, *_callbacks):
            state.tasks.append(asyncio.current_task())
            state.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                state.closing.set()
                try:
                    await state.release.wait()
                finally:
                    # Model SharedStream's transport.abort() cleanup finally:
                    # repeated cancellation still finishes the wire teardown.
                    state.closed.set()

    async def bars():
        state.tasks.append(asyncio.current_task())
        await asyncio.Event().wait()

    monkeypatch.setattr(engine_module, "TossStream", FakeStream)
    monkeypatch.setattr(engine, "toss_bars", bars)
    return state


async def finish_task(engine, state, task):
    engine.stopping = True
    state.release.set()
    if task is not None:
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)


@pytest.mark.asyncio
async def test_borrowed_run_waits_for_ws_cleanup_and_runtime_alone_closes_client(shared_paper, monkeypatch):
    forbid_live_engine(monkeypatch)
    task, state = None, None
    closes = []
    async with shared_paper() as case:
        store = Store("sqlite:///:memory:")
        engine = TradingEngine(case.config, store, paper_only=True, broker_client=case.client)
        state = fake_feeds(monkeypatch, engine)
        original_close = case.client.close

        async def record_close():
            assert state.closed.is_set() and all(item.done() for item in state.tasks)
            assert all(not port.closed for port in case.ports)
            closes.append("runtime-client-close")
            await original_close()

        case.client.close = record_close
        try:
            assert isinstance(engine.live, PaperOnlyLive)
            assert not hasattr(engine.live, "executor") and engine.live.s["armed"] is False
            task = asyncio.create_task(engine.run())
            await asyncio.wait_for(state.started.wait(), 1)
            engine.stopping = True
            await asyncio.wait_for(state.closing.wait(), 2)
            assert not task.done() and not state.closed.is_set()
            assert not case.client.http.is_closed
            assert all(not port.closed for port in case.ports)
            with pytest.raises(BrokerError, match="BROKER_RUNTIME_SESSIONS_ACTIVE"):
                await case.runtime.close()
            assert all(not port.closed for port in case.ports)
            state.release.set()
            await asyncio.wait_for(task, 2)
            assert state.closed.is_set() and all(item.done() for item in state.tasks)
            assert closes == [] and not case.client.http.is_closed
            assert store.load()["worker_status"] == "STOPPED"
            assert case.requests == []
        finally:
            await finish_task(engine, state, task)
            store.engine.dispose()
    assert closes == ["runtime-client-close"]
    assert case.client.http.is_closed and all(port.closed for port in case.ports)


@pytest.mark.asyncio
async def test_second_engine_cancellation_does_not_detach_feed_cleanup_or_unlock(shared_paper, monkeypatch):
    forbid_live_engine(monkeypatch)
    task = None
    async with shared_paper() as case:
        store = Store("sqlite:///:memory:")
        engine = TradingEngine(case.config, store, paper_only=True, broker_client=case.client)
        state = fake_feeds(monkeypatch, engine)
        try:
            task = asyncio.create_task(engine.run())
            await asyncio.wait_for(state.started.wait(), 1)
            task.cancel()
            await asyncio.wait_for(state.closing.wait(), 1)
            assert not state.closed.is_set() and not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert state.closed.is_set()
            assert all(item.done() for item in state.tasks)
            assert not case.client.http.is_closed
            assert all(not port.closed for port in case.ports)
            assert case.requests == []
        finally:
            await finish_task(engine, state, task)
            store.engine.dispose()
    assert case.client.http.is_closed and all(port.closed for port in case.ports)


@pytest.mark.asyncio
async def test_runtime_close_failure_after_real_engine_run_keeps_lease_quarantined(shared_paper, monkeypatch):
    forbid_live_engine(monkeypatch)
    case, store = None, None
    try:
        with pytest.raises(BrokerError, match="BROKER_RUNTIME_SESSIONS_ACTIVE"):
            async with shared_paper() as case:
                store = Store("sqlite:///:memory:")
                engine = TradingEngine(case.config, store, paper_only=True, broker_client=case.client)
                state = fake_feeds(monkeypatch, engine)
                state.release.set()
                engine.stopping = True
                await engine.run()
                assert store.load()["worker_status"] == "STOPPED"
                assert not case.client.http.is_closed

                async def failed_close():
                    raise RuntimeError("SYNTHETIC_CLIENT_CLOSE_FAILED")

                case.client.close = failed_close
        assert case is not None
        assert case.runtime._sessions and not case.client.http.is_closed
        assert all(not port.closed for port in case.ports)
        with pytest.raises(BrokerError, match="BROKER_RUNTIME_SESSIONS_ACTIVE"):
            await case.runtime.close()
        assert all(not port.closed for port in case.ports)
        assert case.requests == []
    finally:
        if case is not None:
            # Test-only cleanup after proving quarantine. No real lease/socket:
            # finish the actual fake HTTP close before clearing the test session.
            await case.client.http.aclose()
            case.runtime._sessions.clear()
            await case.runtime.close()
        if store is not None:
            store.engine.dispose()


@pytest.mark.asyncio
async def test_owned_legacy_paper_engine_still_closes_its_client(monkeypatch):
    forbid_live_engine(monkeypatch)
    config = Settings(_env_file=None, data_source="toss", toss_client_id="synthetic-client",
                      toss_client_secret="synthetic-secret", toss_account_seq="synthetic-account")
    store = Store("sqlite:///:memory:")

    def no_requests(_request):
        pytest.fail("Stopped fake-feed engine attempted broker HTTP")

    engine = TradingEngine(config, store, paper_only=True, broker_transport=httpx.MockTransport(no_requests))
    state = fake_feeds(monkeypatch, engine)
    state.release.set()
    engine.stopping = True
    closed = []
    original_close = engine.client.close

    async def record_close():
        assert store.load()["worker_status"] == "STOPPED"
        closed.append(True)
        await original_close()

    engine.client.close = record_close
    try:
        await engine.run()
        assert closed == [True] and engine.client.http.is_closed
        assert not hasattr(engine.live, "executor") and engine.live.s["armed"] is False
    finally:
        await original_close()
        store.engine.dispose()
