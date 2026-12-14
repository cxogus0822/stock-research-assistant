"""Noise producer/engine shutdown with real threads and synthetic-only collaborators."""
import asyncio
import threading
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.app import engine as engine_module
from backend.app import paper_noise_engine as bridge
from backend.app.domain import iso, utcnow
from tests import test_paper_noise_session as sessions

source_case = sessions.source_case


async def until(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.005)


def engine_case(monkeypatch, *, noise=True, state=None):
    """Run the actual engine loop/finally; bypass only unrelated constructor I/O."""
    e = engine_module.TradingEngine.__new__(engine_module.TradingEngine)
    e.c = SimpleNamespace(data_source="toss")
    e.s = state if state is not None else dict(heartbeat=iso(utcnow() + timedelta(days=1)),
        running=True, paused=False, worker_status="READY", worker_error=None)
    e.paper_only, e._borrowed_client, e.stopping = True, True, False
    e.market_capture, e._noise_adapter = None, None
    e.client = SimpleNamespace(closed=False)
    e.db = SimpleNamespace(pending=lambda: [], touch=lambda state: None)
    e.queue = asyncio.Queue()
    e.controls, e.saved = [], []
    def control(action, *, as_of):
        e.controls.append(action)
        e.s["running"] = False
    e.noise = SimpleNamespace(control=control) if noise else None
    e.persist = lambda: e.saved.append(deepcopy(e.s))
    e.live = SimpleNamespace(request_stop=lambda _: None)
    e.micro = SimpleNamespace(reset=lambda: None)
    e.paper_safety_sweep = lambda: False
    e.p = SimpleNamespace(cancel=lambda: None)
    async def idle():
        await asyncio.Event().wait()
    e.toss_bars = idle
    class Stream:
        def __init__(self, client, **kwargs):
            assert client is e.client
        async def run(self, *_):
            await idle()
    monkeypatch.setattr(engine_module, "TossStream", Stream)
    e.reconcile = lambda: None
    return e


def adapter_case(monkeypatch, tmp_path, *, publisher, queue=None):
    now = utcnow()
    adapter = bridge.NoiseEngineAdapter.__new__(bridge.NoiseEngineAdapter)
    adapter.options = dict(history_base=tmp_path / "history", actions_base=tmp_path / "actions")
    adapter.engine = SimpleNamespace(client=object(), queue=queue or asyncio.Queue())
    adapter.session = SimpleNamespace(context=SimpleNamespace(symbol="SOXL", day=now.date().isoformat(),
        opening=now - timedelta(minutes=30), closing=now + timedelta(hours=1)))
    async def history(*args, **kwargs):
        return {"captures": [], "report": {"as_of": iso(now)}}
    async def actions(*args, **kwargs):
        return dict(completed_at=iso(now), nyse_pages=[], nyse_recheck=None,
                    yahoo_capture=(b"", {}), issuer_capture=(b"", {}))
    monkeypatch.setattr(bridge, "collect_history", history)
    monkeypatch.setattr(bridge, "collect_target_actions", actions)
    monkeypatch.setattr(bridge, "publish_toss_history", publisher)
    monkeypatch.setattr(bridge, "publish_actions", publisher)
    monkeypatch.setattr(bridge, "utcnow", lambda: now)
    return adapter


async def test_publication_preserves_normal_result_and_original_exception():
    sentinel = object()
    assert await bridge._publish_in_thread(lambda: sentinel) is sentinel
    original = OSError("synthetic publication failure")
    def fail():
        raise original
    with pytest.raises(OSError) as raised:
        await bridge._publish_in_thread(fail)
    assert raised.value is original


@pytest.mark.parametrize("producer", ["poll_prefix", "poll_actions"])
@pytest.mark.parametrize("publication_fails", [False, True])
async def test_cancelled_producer_waits_for_real_publication_thread_and_never_retries(
        monkeypatch, tmp_path, producer, publication_fails):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = OSError("synthetic publication failure during cancellation")
    def publish(*args, **kwargs):
        started.set()
        try:
            assert release.wait(5)
            if publication_fails:
                raise original
            return SimpleNamespace(archive_id="synthetic", report=lambda: {"complete": True})
        finally:
            finished.set()
    adapter = adapter_case(monkeypatch, tmp_path, publisher=publish)
    task = asyncio.create_task(getattr(adapter, producer)())
    try:
        await until(started.is_set)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and not finished.is_set()
        release.set()
        if publication_fails:
            with pytest.raises(OSError) as raised:
                await task
            assert raised.value is original
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        assert finished.is_set() and adapter.engine.queue.empty()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_engine_does_not_finish_before_cancelled_prefix_publication_thread(monkeypatch, tmp_path):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    def publish(*args, **kwargs):
        started.set()
        try:
            assert release.wait(5)
            return SimpleNamespace(archive_id="synthetic", report=lambda: {"complete": True})
        finally:
            finished.set()
    engine = engine_case(monkeypatch)
    adapter = adapter_case(monkeypatch, tmp_path, publisher=publish, queue=engine.queue)
    producers = []
    async def bars():
        producers.append(asyncio.current_task())
        await adapter.poll_prefix()
    engine.toss_bars = bars
    save = engine.persist
    def persist():
        if engine.s["worker_status"] == "STOPPED":
            assert finished.is_set()
        save()
    engine.persist = persist
    task = asyncio.create_task(engine.run())
    try:
        await until(started.is_set)
        engine.stopping = True
        await until(lambda: producers[0].cancelling() > 0)
        for _ in range(2):
            producers[0].cancel()
            await asyncio.sleep(0)
        assert not task.done() and not producers[0].done() and not finished.is_set()
        assert not engine.client.closed and engine.s["worker_status"] == "RUNNING"
        release.set()
        await task
        assert finished.is_set() and producers[0].done()
        assert engine.s["worker_status"] == "STOPPED" and engine.controls == ["stop"]
        assert not engine.client.closed  # Borrowed client still belongs to runtime.
    finally:
        engine.stopping = True
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "returned"])
async def test_noise_stop_detects_preexisting_producer_failure_but_allows_normal_return(monkeypatch, outcome):
    engine = engine_case(monkeypatch)
    engine.stopping = True
    async def completed():
        if outcome == "failed":
            raise OSError("synthetic producer failed just before stop")
        if outcome == "cancelled":
            raise asyncio.CancelledError
    prior = asyncio.create_task(completed(), name="bar_poll")
    await asyncio.gather(prior, return_exceptions=True)
    original = asyncio.create_task
    def create(coroutine, *, name=None, **kwargs):
        if name == "bar_poll":
            coroutine.close()
            return prior
        return original(coroutine, name=name, **kwargs)
    monkeypatch.setattr(engine_module.asyncio, "create_task", create)
    if outcome == "returned":
        await engine.run()
        assert engine.s["worker_status"] == "STOPPED" and engine.controls == ["stop"]
    else:
        with pytest.raises(RuntimeError, match="^PAPER_NOISE_WORKER_SHUTDOWN_FAILED$"):
            await engine.run()
        assert engine.s["worker_status"] == "FAILED" and engine.controls == []
        assert engine.s["worker_error"] == {"task": "bar_poll", "cause": "OSError" if outcome == "failed" else "CancelledError"}


@pytest.mark.parametrize("noise", [True, False])
async def test_cleanup_exception_is_fatal_only_for_noise_and_never_becomes_normal_stop(monkeypatch, noise):
    engine = engine_case(monkeypatch, noise=noise)
    started = asyncio.Event()
    async def bars():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise OSError("synthetic producer cleanup failed")
    engine.toss_bars = bars
    task = asyncio.create_task(engine.run())
    await started.wait()
    engine.stopping = True
    if noise:
        with pytest.raises(RuntimeError, match="^PAPER_NOISE_WORKER_SHUTDOWN_FAILED$"):
            await task
        assert engine.s["worker_status"] == "FAILED" and engine.controls == []
    else:
        await task
        assert engine.s["worker_status"] == "STOPPED"


async def test_cleanup_failure_does_not_replace_original_engine_exception(monkeypatch):
    engine = engine_case(monkeypatch)
    started = asyncio.Event()
    original = ValueError("synthetic primary engine failure")
    async def bars():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise OSError("synthetic secondary cleanup failure")
    class FailedQueue:
        async def get(self):
            await started.wait()
            raise original
    engine.toss_bars, engine.queue = bars, FailedQueue()
    with pytest.raises(ValueError) as raised:
        await engine.run()
    assert raised.value is original
    assert engine.s["worker_status"] == "FAILED" and engine.controls == []


@pytest.mark.parametrize("noise", [True, False])
async def test_stop_during_queue_wait_skips_noise_event_and_preserves_legacy_behavior(monkeypatch, noise):
    engine = engine_case(monkeypatch, noise=noise)
    applied = []
    class Queue:
        async def get(self):
            engine.stopping = True
            return "message", {"synthetic": True}
    engine.queue, engine.ws_message = Queue(), applied.append
    await engine.run()
    assert applied == ([] if noise else [{"synthetic": True}])
    assert engine.s["worker_status"] == "STOPPED"


@pytest.mark.parametrize("position", ["pending_buy", "partial_sell"])
async def test_real_aggregate_normal_stop_cancels_buy_and_preserves_partial_sell(
        source_case, tmp_path, monkeypatch, position):
    case = sessions.make_session(source_case, tmp_path)
    try:
        _, at = sessions.submit(case)
        if position == "partial_sell":
            assert sessions.trade(case, at + timedelta(seconds=1))
            assert sessions.trade(case, at + timedelta(seconds=2), price=103.)
            assert sessions.trade(case, at + timedelta(seconds=3), price=103., volume=100.)
            assert case.p.s["position"]["quantity"] == 1
        before = deepcopy(case.p.s)
        now = at + timedelta(seconds=4)
        monkeypatch.setattr(engine_module, "utcnow", lambda: now)
        engine = engine_case(monkeypatch, state=case.p.s)
        engine.noise = case.session
        engine.persist = lambda: case.session.persist(now)
        engine.stopping = True
        await engine.run()
        saved = case.store.load()
        assert saved["worker_status"] == "STOPPED" and saved["running"] is False
        assert saved["fills"] == before["fills"] and saved["position"] == before["position"]
        if position == "pending_buy":
            assert saved["orders"][-1]["side"] == "BUY" and saved["orders"][-1]["status"] == "CANCELLED"
        else:
            assert saved["orders"] == before["orders"]
            assert saved["paper_exit_intent"] == before["paper_exit_intent"] is not None
    finally:
        case.store.engine.dispose()


async def test_noise_producer_may_return_after_stop_during_empty_queue_wait(monkeypatch):
    engine = engine_case(monkeypatch)
    async def bars():
        engine.stopping = True
    engine.toss_bars = bars
    await engine.run()
    assert engine.s["worker_status"] == "STOPPED" and engine.controls == ["stop"]


@pytest.mark.parametrize("noise", [True, False])
async def test_capture_close_uses_unbounded_join_only_for_noise(monkeypatch, noise):
    engine = engine_case(monkeypatch, noise=noise)
    timeouts = []
    def close(timeout=3):
        timeouts.append(timeout)
        return {"status": "CLOSED"}
    engine.market_capture = SimpleNamespace(snapshot=lambda: {"status": "OPEN"}, close=close)
    engine.stopping = True
    await engine.run()
    assert timeouts == ([None] if noise else [3])
    assert engine.s["market_journal"] == {"status": "CLOSED"}


async def test_repeated_owner_cancel_drains_producer_then_capture_before_return(monkeypatch, tmp_path):
    publishing, published = threading.Event(), threading.Event()
    release_publish, release_close = threading.Event(), threading.Event()
    closing, closed = threading.Event(), threading.Event()
    sequence = []
    def publish(*args, **kwargs):
        publishing.set()
        assert release_publish.wait(5)
        sequence.append("published")
        published.set()
        return SimpleNamespace(archive_id="synthetic", report=lambda: {"complete": True})
    def close(timeout=3):
        assert timeout is None and published.is_set()
        sequence.append("closing")
        closing.set()
        assert release_close.wait(5)
        sequence.append("closed")
        closed.set()
        return {"status": "CLOSED"}
    engine = engine_case(monkeypatch)
    engine.market_capture = SimpleNamespace(snapshot=lambda: {"status": "OPEN"}, close=close)
    adapter = adapter_case(monkeypatch, tmp_path, publisher=publish, queue=engine.queue)
    engine.toss_bars = adapter.poll_prefix
    task = asyncio.create_task(engine.run())
    try:
        await until(publishing.is_set)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(.01)
            assert not task.done() and not published.is_set() and not closing.is_set()
        release_publish.set()
        await until(closing.is_set)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(.01)
            assert not task.done() and not closed.is_set() and not engine.client.closed
        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sequence == ["published", "closing", "closed"]
        assert closed.is_set() and engine.controls == [] and not engine.client.closed
    finally:
        release_publish.set()
        release_close.set()
        await asyncio.gather(task, return_exceptions=True)
