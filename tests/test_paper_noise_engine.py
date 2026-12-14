"""Real PAPER bridge/SQLite and protected shared client; synthetic market inputs."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from backend.app import engine as engine_module
from backend.app import paper_noise_engine as bridge_module
from backend.app.domain import iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.paper_broker_transport import PaperBrokerTransport
from backend.app.paper_noise_session import NoisePaperSession
from backend.app.portfolio import PaperPortfolio
from backend.app.storage import Store
from backend.app.toss import TossStream
from tests.test_paper_noise_session import configuration, prefix_archive, session_options
from tests.test_paper_noise_session import source_case as source_case
from tests.test_paper_shared_engine import shared_paper as shared_paper


@pytest.fixture
def build_engine(source_case, shared_paper, tmp_path, monkeypatch):
    @asynccontextmanager
    async def build():
        async with shared_paper() as shared:
            config = configuration(symbols=["SOXL"], toss_client_id=shared.config.toss_client_id,
                toss_client_secret=shared.config.toss_client_secret,
                toss_account_seq=shared.config.toss_account_seq)
            store = Store("sqlite:///" + str(tmp_path / "noise.db"))
            options = session_options(source_case)
            clock = [options.pop("as_of")]
            monkeypatch.setattr(engine_module, "utcnow", lambda: clock[0])
            monkeypatch.setattr(bridge_module, "utcnow", lambda: clock[0])
            p = PaperPortfolio(config, observe_directional=False)
            p.s.update(strategy="noise_area", enabled_strategies=["noise_area"], paper_profile_id="noise-test")
            store.save(p.s, [("positions", "SOXL", p.s["position"])])
            NoisePaperSession(p, store, **options, as_of=clock[0], initialize=True)
            async with shared.runtime.session(config, priority="background", read_only=True,
                    transport=PaperBrokerTransport(httpx.MockTransport(shared.handler))) as client:
                engine = TradingEngine(config, store, paper_only=True,
                    paper_profile_id="noise-test", broker_client=client, noise_options=options)
                case = SimpleNamespace(engine=engine, config=config, store=store, client=client,
                    options={**options, "as_of": clock[0]}, clock=clock,
                    root=source_case["root"], shared=shared)
                try:
                    yield case
                    assert shared.requests == [], "Unexpected HTTP dispatch in engine fixture"
                finally:
                    store.engine.dispose()
    return build


def connected(case):
    e = case.engine
    ctx = e.noise.context
    e.s.update(ws_status="CONNECTED", reconciled=True)
    e.s["broker_account"] = {"calendar": {"today": {"date": ctx.day,
        "regularMarket": {"startTime": iso(ctx.opening), "endTime": iso(ctx.closing)}}}}


def tick(case, at, *, price=105., volume=200.):
    case.clock[0] = at
    e = case.engine
    e.ws_message({"topic": "orderbook:us:SOXL", "data": {"timestamp": iso(at),
        "bids": [{"price": price-.01, "volume": 1000}],
        "asks": [{"price": price+.01, "volume": 1000}]}})
    e.ws_message({"topic": "trade:us:SOXL", "data": {"timestamp": iso(at),
        "price": price, "volume": volume}})


def control(case, action, **payload):
    ident = uuid4().hex
    case.store.enqueue(ident, {"action": action, **payload})
    cmd = next(row for row in case.store.pending() if row["id"] == ident)
    # Synthetic clock; preserve the real SQL command acknowledgement path.
    cmd["created"] = iso(case.clock[0])
    case.engine.command(cmd)
    return ident


def prefix(case, *, minutes=30, now=None):
    archived, at = prefix_archive(case, minutes=minutes)
    case.clock[0] = now or at
    case.engine._noise_adapter.event("noise_prefix", archived.archive_id, now=case.clock[0])
    return archived, at


def enable(case):
    connected(case)
    control(case, "start")
    control(case, "resume")


@pytest.mark.asyncio
async def test_explicit_restore_disables_entry_and_has_only_market_stream(build_engine):
    async with build_engine() as c:
        e = c.engine
        assert e.noise is not None and not e.p.observe_directional
        assert e.s["running"] is False and e.s["paused"] is True
        assert e.s["entry_history"]["ready"] is False
        assert e.noise_binding == e.noise.binding
        old = e.noise_binding
        old["day"] = "changed"
        assert e.noise_binding["day"] != "changed"
        topics = TossStream(c.client, personal=False).declaration()
        assert [row["type"] for row in topics] == ["trade:us", "orderbook:us"]
        assert TossStream(c.client).declaration()[-1]["type"] == "personal:order"
        e.persist()
        assert c.store.load()["running"] is False
        assert not c.store.records("live_orders")


@pytest.mark.asyncio
async def test_raw_prefix_submits_and_only_later_trade_fills_once(build_engine, monkeypatch):
    async with build_engine() as c:
        e = c.engine
        for name in ("on_bar", "execute_pending", "refresh_passive", "cancel", "kill"):
            monkeypatch.setattr(e.p, name, lambda *a, **kw: pytest.fail("Legacy account mutation"))
        enable(c)
        archived, at = prefix_archive(c)
        tick(c, at)
        e._noise_adapter.event("noise_prefix", archived.archive_id, now=at)
        assert len(e.s["orders"]) == 1 and e.s["position"]["quantity"] == 0
        tick(c, at)  # Same event that was already seen before order creation.
        assert e.s["position"]["quantity"] == 0
        tick(c, at + timedelta(seconds=1))
        assert e.s["position"]["quantity"] == 2
        assert e.s["orders"][0]["status"] == "CANCELLED"
        assert len(e.s["fills"]) == 1
        tick(c, at + timedelta(seconds=1))
        assert len(e.s["fills"]) == 1
        assert c.store.load()["position"] == e.s["position"]
        assert len(c.store.records("bars")) == 30
        assert len(c.store.records("noise_prefix_observations")) == 1


@pytest.mark.asyncio
async def test_failed_prefix_cancels_buy_and_stale_prefix_does_not_replay(build_engine):
    async with build_engine() as c:
        enable(c)
        archived, at = prefix_archive(c)
        tick(c, at)
        e = c.engine
        e._noise_adapter.event("noise_prefix", archived.archive_id, now=at)
        assert e.s["orders"][0]["status"] in {"OPEN", "SUBMITTED"}
        c.clock[0] = at + timedelta(seconds=1)
        e._noise_adapter.event("noise_prefix_failed", None, now=c.clock[0])
        assert e.s["orders"][0]["status"] == "CANCELLED"
        tick(c, at + timedelta(seconds=2))
        assert not e.s["fills"]
        c.clock[0] = at + timedelta(minutes=2)
        e._noise_adapter.event("noise_prefix", archived.archive_id, now=c.clock[0])
        assert len(e.s["orders"]) == 1
        assert not e.s["entry_history"]["ready"]


@pytest.mark.asyncio
async def test_action_failure_cannot_block_protective_sell_and_stop_preserves_it(build_engine):
    async with build_engine() as c:
        enable(c)
        archived, at = prefix_archive(c)
        tick(c, at)
        e = c.engine
        e._noise_adapter.event("noise_prefix", archived.archive_id, now=at)
        tick(c, at + timedelta(seconds=1))
        assert e.s["position"]["quantity"] == 2
        c.clock[0] = at + timedelta(seconds=2)
        e._noise_adapter.event("noise_actions_failed", None, now=c.clock[0])
        tick(c, at + timedelta(seconds=3), price=99.)
        # Initial stop produces an exit; triggering trade cannot fill it.
        sell = e.s["orders"][-1]
        assert sell["side"] == "SELL" and e.s["position"]["quantity"] == 2
        control(c, "stop")
        assert sell["status"] in {"SUBMITTED", "OPEN"}
        intent = deepcopy(e.s["paper_exit_intent"])
        control(c, "cancel")
        assert e.s["paper_exit_intent"] == intent
        control(c, "start")
        tick(c, at + timedelta(seconds=4), price=99.)
        assert e.s["position"]["quantity"] == 0
        assert not e.s["paper_exit_intent"]
        assert not e.noise.status(as_of=c.clock[0])["entry_ready"]


@pytest.mark.asyncio
async def test_commands_reject_policy_live_and_future_without_poisoning(build_engine):
    async with build_engine() as c:
        e = c.engine
        for action, payload in [("live_start", {}), ("strategy", {"strategy": "multifactor"}),
                                ("kill", {"level": 3})]:
            ident = control(c, action, **payload)
            assert c.store.command(ident)["status"] == "FAILED"
        assert e.s["strategy"] == "noise_area" and e.s["kill_level"] == 0
        control(c, "start")
        assert e.s["running"] is True
        with pytest.raises(RuntimeError, match="LEGACY_BARS_FORBIDDEN"):
            e.ingest([])
        with pytest.raises(RuntimeError, match="LEGACY_REPAIR_FORBIDDEN"):
            e.apply_history_repair({})
        assert e.history_repair_request("SOXL", c.clock[0]) is None
        assert await e.queue_history_repair() is False


@pytest.mark.asyncio
async def test_reconcile_reads_calendar_only_with_account_present(build_engine, monkeypatch):
    async with build_engine() as c:
        async def forbidden(*args, **kwargs):
            pytest.fail("PAPER Noise must not read live accounts or orders")
        for name in ("accounts", "holdings", "buying_power", "commissions", "orders"):
            monkeypatch.setattr(c.client, name, forbidden)
        async def calendar(day):
            return {"today": {"date": day}}
        monkeypatch.setattr(c.client, "calendar", calendar)
        await c.engine.reconcile()
        kind, value = c.engine.queue.get_nowait()
        assert kind == "reconciled" and value["holdings"] is None


@pytest.mark.asyncio
async def test_aggregate_failure_escapes_frame_quarantine(build_engine, monkeypatch):
    async with build_engine() as c:
        connected(c)
        def fail(**kwargs):
            raise ValueError("synthetic private details")
        monkeypatch.setattr(c.engine.noise, "on_trade", fail)
        with pytest.raises(RuntimeError, match="^PAPER_NOISE_TRADE_FAILED$"):
            tick(c, c.clock[0] + timedelta(seconds=1))


@pytest.mark.asyncio
async def test_prefix_producer_publishes_raw_before_queue_and_never_mutates_account(build_engine, monkeypatch):
    async with build_engine() as c:
        e = c.engine
        archive, at = prefix_archive(c)
        c.clock[0] = at
        before = deepcopy(e.s)
        calls = []
        async def collect(client, **kwargs):
            assert client is c.client
            assert kwargs["interval"] == "1m" and kwargs["max_pages"] == 3
            calls.append("read")
            return {"captures": ["synthetic capture"], "report": {"as_of": iso(at)}}
        def publish(base, captures, **kwargs):
            assert captures == ["synthetic capture"]
            calls.append("archive")
            return archive
        async def sleep(_):
            raise asyncio.CancelledError
        monkeypatch.setattr(bridge_module, "collect_history", collect)
        monkeypatch.setattr(bridge_module, "publish_toss_history", publish)
        monkeypatch.setattr(bridge_module.asyncio, "sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await e.toss_bars()
        assert calls == ["read", "archive"]
        assert e.queue.get_nowait() == ("noise_prefix", archive.archive_id)
        assert e.s == before


@pytest.mark.asyncio
async def test_noise_options_are_required_before_existing_ledger_can_be_adopted(build_engine):
    async with build_engine() as c:
        before = deepcopy(c.store.load())
        with pytest.raises(ValueError, match="PAPER_NOISE_OPTIONS_REQUIRED"):
            TradingEngine(c.config, c.store, paper_only=True, paper_profile_id="noise-test", broker_client=c.client)
        assert c.store.load() == before
        with pytest.raises(ValueError, match="PAPER_NOISE_CONFIGURATION_INVALID"):
            TradingEngine(c.config, None, paper_only=True, paper_profile_id="noise-test",
                          noise_options={key: value for key, value in c.options.items() if key != "as_of"})


@pytest.mark.asyncio
async def test_real_engine_loop_drains_all_producers_and_keeps_borrowed_client(build_engine, monkeypatch):
    async with build_engine() as c:
        e = c.engine
        archived, at = prefix_archive(c)
        c.clock[0] = at
        cleaned = set()
        async def blocked(name):
            try:
                await asyncio.Future()
            finally:
                cleaned.add(name)
        class Stream:
            def __init__(self, client, *, personal):
                assert client is c.client and personal is False
            async def run(self, message, status, reconcile):
                await status("CONNECTED")
                await e.queue.put(("noise_prefix", archived.archive_id))
                # Keep the producer alive until the consumer has saved its event.
                while not e.s["history"]:
                    await asyncio.sleep(.01)
                e.stopping = True
                await blocked("stream")
        monkeypatch.setattr(engine_module, "TossStream", Stream)
        monkeypatch.setattr(e, "toss_bars", lambda: blocked("bars"))
        monkeypatch.setattr(e._noise_adapter, "poll_actions", lambda: blocked("actions"))
        await e.run()
        assert cleaned == {"stream", "bars", "actions"}
        assert c.client.http.is_closed is False
        saved = c.store.load()
        assert saved["worker_status"] == "STOPPED" and saved["running"] is False
        assert saved["ws_status"] == "DISCONNECTED" and saved["reconciled"] is False
        assert len(saved["history"]) == 30
        assert not saved["orders"]


@pytest.mark.asyncio
async def test_action_producer_failure_is_an_explicit_event_not_entry_authority(build_engine, monkeypatch):
    async with build_engine() as c:
        e = c.engine
        original = deepcopy(e.s)
        async def fail(**kwargs):
            raise ValueError("synthetic upstream payload")
        async def sleep(_):
            raise asyncio.CancelledError
        monkeypatch.setattr(bridge_module, "collect_target_actions", fail)
        monkeypatch.setattr(bridge_module.asyncio, "sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await e._noise_adapter.poll_actions()
        assert e.queue.get_nowait() == ("noise_actions_failed", None)
        assert e.s == original


@pytest.mark.asyncio
async def test_calendar_disagreement_blocks_entry_and_does_not_override_context(build_engine):
    async with build_engine() as c:
        enable(c)
        archived, at = prefix_archive(c)
        tick(c, at)
        e = c.engine
        regular = e.s["broker_account"]["calendar"]["today"]["regularMarket"]
        regular["endTime"] = iso(e.noise.context.closing - timedelta(hours=1))
        e._noise_adapter.event("noise_prefix", archived.archive_id, now=at)
        assert not e.s["orders"]
        assert not e.s["entry_history"]["ready"]
        assert not e.s["noise_status"]["entry_inputs_ready"]


@pytest.mark.asyncio
async def test_restart_preserves_sell_and_requires_fresh_prefix(build_engine):
    async with build_engine() as c:
        enable(c)
        archived, at = prefix_archive(c)
        tick(c, at)
        e = c.engine
        e._noise_adapter.event("noise_prefix", archived.archive_id, now=at)
        tick(c, at + timedelta(seconds=1))
        tick(c, at + timedelta(seconds=2), price=99.)
        before = deepcopy(e.s["orders"][-1])
        assert before["side"] == "SELL"
        e.persist()
        fresh = TradingEngine(c.config, c.store, paper_only=True, paper_profile_id="noise-test",
            broker_client=c.client, noise_options={k: v for k, v in c.options.items() if k != "as_of"})
        assert fresh.s["orders"][-1] == before
        assert fresh.s["position"]["quantity"] == 2
        assert fresh.s["running"] is False and fresh.s["paused"] is True
        assert fresh._noise_adapter.prefix_failed is True
        assert fresh.s["paper_exit_intent"] == e.s["paper_exit_intent"]


@pytest.mark.parametrize("recover", [False, True])
async def test_prefix_failure_retry_is_bounded_within_same_minute(monkeypatch, tmp_path, recover):
    at = timestamp("2026-10-26T14:00:00+00:00")
    clock, calls, sleeps = [at], [], []
    adapter = bridge_module.NoiseEngineAdapter.__new__(bridge_module.NoiseEngineAdapter)
    adapter.session = SimpleNamespace(context=SimpleNamespace(symbol="SOXL",
        opening=at - timedelta(minutes=30), closing=at + timedelta(hours=6)))
    adapter.options = {"history_base": tmp_path}
    adapter.engine = SimpleNamespace(client=object(), queue=asyncio.Queue())
    async def collect(client, **kwargs):
        calls.append(kwargs["before"])
        if len(calls) == 1 or not recover:
            raise ValueError("synthetic collection failure")
        return {"captures": [], "report": {"as_of": iso(clock[0])}}
    def publish(*args, **kwargs):
        return SimpleNamespace(archive_id="synthetic-archive", report=lambda: {"complete": True})
    async def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += timedelta(seconds=10)
        if len(sleeps) == 4:
            raise asyncio.CancelledError
    monkeypatch.setattr(bridge_module, "utcnow", lambda: clock[0])
    monkeypatch.setattr(bridge_module, "collect_history", collect)
    monkeypatch.setattr(bridge_module, "publish_toss_history", publish)
    monkeypatch.setattr(bridge_module.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await adapter.poll_prefix()
    assert calls == [at, at]
    assert adapter.engine.queue.get_nowait() == ("noise_prefix_failed", None)
    assert adapter.engine.queue.get_nowait() == (("noise_prefix", "synthetic-archive") if recover
                                                else ("noise_prefix_failed", None))
    assert adapter.engine.queue.empty()


async def test_prefix_rest_confirmation_uses_first_page_receipt(build_engine, monkeypatch):
    async with build_engine() as c:
        archive, at = prefix_archive(c)
        c.clock[0] = at
        receipt = at - timedelta(seconds=21)
        monkeypatch.setattr(bridge_module, "load_toss_history", lambda *a, **kw: SimpleNamespace(
            report=lambda: {"received_at": iso(at), "pages": [{"received_at": iso(receipt)},
                                                              {"received_at": iso(at)}]}))
        c.engine._noise_adapter.event("noise_prefix", archive.archive_id, now=at)
        assert c.engine.price_validation.references == {}
        c.engine.db.touch(c.engine.s)
        assert c.engine.db.load()["noise_status"] == c.engine.s["noise_status"]
