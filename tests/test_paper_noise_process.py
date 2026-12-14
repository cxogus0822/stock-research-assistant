"""Real PAPER lifecycle/SQLite/engine with fake broker, streams, capture and signals."""
import asyncio
import signal
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.app import engine as engine_module
from backend.app import (
    noise_runtime_observations,
    paper_noise_capture,
    paper_noise_engine,
    paper_profile,
    paper_runtime,
)
from backend.app import paper_noise_process as process
from backend.app.domain import iso
from backend.app.engine import TradingEngine
from backend.app.paper_noise_session import NoisePaperSession
from backend.app.portfolio import PaperPortfolio
from tests.test_paper_noise_lifecycle import cloned, initialize, opened, read
from tests.test_paper_noise_lifecycle import shared as shared_fixture
from tests.test_paper_noise_lifecycle import source_case as source_case
from tests.test_paper_runtime import runtime_record


@pytest.fixture(scope="module")
def initialized_process(tmp_path_factory, source_case):
    root = tmp_path_factory.mktemp("noise-process-initialized")
    source = root / "fixture.py"
    source.write_bytes(b"VERSION = 1\n")
    sources = {"fixture.py": source}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(paper_runtime, "_now", lambda: iso(source_case["options"]["as_of"]))
        profile = initialize(root / "profiles", sources, source_case)
    from tests.test_paper_runtime import isolated_settings
    return SimpleNamespace(base=root / "profiles", profile=profile, source_paths=sources,
        settings=isolated_settings(), path=paper_profile.profile_database_path(root / "profiles", profile),
        options=dict(inputs_base=source_case["root"] / "inputs", inputs_id=source_case["bundle_id"],
                     history_base=source_case["root"] / "history", actions_base=source_case["root"] / "actions"),
        as_of=source_case["options"]["as_of"], source=source_case)


@pytest.fixture
def shared(tmp_path, monkeypatch):
    return shared_fixture.__wrapped__(None, tmp_path, monkeypatch)


@pytest.fixture
def harness(initialized_process, tmp_path, monkeypatch, shared):
    case = cloned(initialized_process, tmp_path)
    now = case.as_of + timedelta(seconds=1)
    for module in (process, engine_module, paper_noise_engine, noise_runtime_observations):
        monkeypatch.setattr(module, "utcnow", lambda: now)
    monkeypatch.setattr(paper_runtime, "_now", lambda: iso(now))
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(paper_profile, "datetime", FrozenDateTime)
    state = SimpleNamespace(case=case, shared=shared, now=now, captures=[], cleanups=set(), owners=[], engines=[],
                            failure=None, stop=process.NoiseProcessStop(), started=[], scopes=[], runtimes=[])

    class Capture:
        def __init__(self):
            self.closed = False
        def snapshot(self):
            return {"enabled": True, "closed": self.closed, "synthetic": True}
        def message(self, item):
            pass
        def status(self, item):
            pass
        def close(self, *, timeout=None):
            assert timeout is None
            if self.closed:
                return self.snapshot()
            assert {"stream", "bars", "actions"} <= state.cleanups
            assert runtime_record(case.path)["phase"] == "ACTIVE"
            state.cleanups.add("capture")
            if state.failure == "capture_close":
                raise OSError("synthetic secret-bearing capture close failure")
            self.closed = True
            return self.snapshot()
    def capture_factory(**kwargs):
        assert kwargs["context"].day == case.source["options"]["day"]
        assert kwargs["source_paths"] == case.source_paths
        assert kwargs["root"] == tmp_path / "capture"
        if state.failure == "capture_setup":
            raise OSError("synthetic capture setup failure")
        capture = Capture()
        state.captures.append(capture)
        return capture
    monkeypatch.setattr(paper_noise_capture, "make_noise_capture", capture_factory)

    @asynccontextmanager
    async def scope(*, shared_broker_root, config):
        assert asyncio.current_task() is state.owner
        assert shared_broker_root == shared.root
        assert runtime_record(case.path)["phase"] == "CLEAN"
        state.scopes.append("enter")
        if state.failure == "guardian":
            raise RuntimeError("synthetic guardian unavailable")
        from backend.app.broker_runtime import BrokerRuntime
        owner = BrokerRuntime(shared.root, config)
        state.runtimes.append(owner)
        try:
            await owner.__aenter__()
            if state.failure == "stop_after_join":
                state.stop.request("SIGNAL_SIGTERM")
            yield owner
        finally:
            state.scopes.append("exit")
            if state.failure == "client_close" and owner._sessions:
                # Verify quarantine before test-only cleanup of the fake transport.
                assert owner._state == "DRAINING"
                state.quarantined = True
                for client in list(owner._sessions.values()):
                    client._coordinated_http._raw.transport.aclose = lambda: asyncio.sleep(0)
                    await client.http.aclose()
                owner._sessions.clear()
            await owner.close()
    monkeypatch.setattr(process, "broker_process_scope", scope)
    original_run = paper_runtime.PaperSession.run
    async def same_owner(self, *args, **kwargs):
        assert asyncio.current_task() is self._owner_task is state.owner
        state.owners.append(self._owner_task)
        return await original_run(self, *args, **kwargs)
    monkeypatch.setattr(paper_runtime.PaperSession, "run", same_owner)

    async def blocked(name):
        try:
            await asyncio.Future()
        finally:
            state.cleanups.add(name)
    class Stream:
        def __init__(self, client, *, personal):
            assert personal is False
            self.client = client
        async def run(self, message, status, reconcile):
            engine = state.stop._engine
            state.engines.append(engine)
            state.started.append((engine.s["running"], engine.s["paused"]))
            try:
                assert self.client is engine.client
                assert engine._borrowed_client and engine.paper_only
                # The real profile lock is retained while a producer is active.
                with pytest.raises(ValueError, match="PAPER_PROFILE_ALREADY_RUNNING"):
                    with paper_runtime.profile_writer_lock(case.base, case.profile["profile_id"]):
                        pytest.fail("Second profile writer entered")
                if state.failure == "worker":
                    raise RuntimeError("synthetic provider secret must not escape")
                assert await self.client.accounts() == []
                await status("CONNECTED")
                state.stop.request("SIGNAL_SIGTERM")
                state.stop.request("SIGNAL_SIGINT")
                await asyncio.Future()
            finally:
                state.cleanups.add("stream")
    monkeypatch.setattr(engine_module, "TossStream", Stream)
    monkeypatch.setattr(TradingEngine, "toss_bars", lambda self: blocked("bars"))
    monkeypatch.setattr(paper_noise_engine.NoiseEngineAdapter, "poll_actions", lambda self: blocked("actions"))

    class Raw(shared.raw):
        async def aclose(self):
            if state.captures:
                assert "capture" in state.cleanups
            assert runtime_record(case.path)["phase"] == "ACTIVE"
            if state.failure == "client_close":
                raise OSError("synthetic private close failure")
            await super().aclose()
    state.raw = Raw(case.path)
    async def run(**kwargs):
        state.owner = asyncio.current_task()
        async with asyncio.timeout(30):
            return await process.run_noise_profile(case.base, case.profile["profile_id"],
            credential_settings=case.settings, noise_options=case.options, shared_broker_root=shared.root,
            capture_root=tmp_path / "capture", source_paths=case.source_paths,
            broker_transport=state.raw, stop=state.stop, **kwargs)
    state.run = run
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [False, True])
async def test_run_real_engine_same_owner_clean_only_after_all_cleanup(harness, start):
    h = harness
    before = read(h.case)
    result = await h.run(start_paper=start)
    assert result["status"] == "STOPPED" and result["reason"] == "SIGNAL_SIGTERM"
    assert result["phase"] == "CLEAN" and result["flat"] is True and result["pending_orders"] == 0
    assert h.started == [(start, not start)] and len(h.owners) == 1
    assert h.cleanups == {"stream", "bars", "actions", "capture"}
    assert h.captures[0].closed and result["capture"]["closed"]
    assert result["capture_evidence"]["artifact_verified"] is False
    assert result["capture_evidence"]["evidence_incomplete"] is True
    assert h.shared.closed == ["ACTIVE"] and not h.shared.held and h.stop._engine is None
    state = read(h.case, as_of=h.now)
    assert state["cash"] == before["cash"] and state["fills"] == [] and state["orders"] == []
    assert state["running"] is False and state["paused"] is True
    assert len(h.shared.calls) == 2
    assert [request.method for request in h.shared.calls] == ["POST", "GET"]  # synthetic auth + safe read only


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["worker", "capture_close", "client_close"])
async def test_worker_or_close_failure_is_fatal_and_never_reports_clean(harness, failure):
    h = harness
    h.failure = failure
    with pytest.raises((RuntimeError, ValueError), match="PAPER_WORKER_FAILED") as captured:
        await h.run(start_paper=True)
    assert "secret" not in str(captured.value) and "private" not in str(captured.value)
    assert runtime_record(h.case.path)["phase"] == "FATAL"
    assert h.stop._engine is None and not h.shared.held
    if failure == "client_close":
        assert h.quarantined is True


@pytest.mark.asyncio
async def test_capture_verification_runs_after_client_close_before_runtime_and_lock_release(harness, monkeypatch):
    h = harness
    calls = []
    report = {"artifact_verified": False, "reason": "SYNTHETIC_UNVERIFIED", "evidence_incomplete": True}

    def verify(capture):
        assert capture.closed and "capture" in h.cleanups
        assert h.shared.closed == ["ACTIVE"] and h.shared.held
        assert h.runtimes[0]._state == "OPEN"
        assert runtime_record(h.case.path)["phase"] == "CLEAN"
        with pytest.raises(ValueError, match="PAPER_PROFILE_ALREADY_RUNNING"):
            with paper_runtime.profile_writer_lock(h.case.base, h.case.profile["profile_id"]):
                pytest.fail("Profile lock released before evidence verification")
        calls.append(capture)
        return report

    monkeypatch.setattr(paper_noise_capture, "finish_capture_evidence", verify)
    result = await h.run()
    assert calls == h.captures and result["capture_evidence"] == report
    assert result["phase"] == "CLEAN" and not h.shared.held


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "worker", "capture_close", "capture_setup"])
async def test_rest_journal_closes_after_worker_cleanup_before_owner_and_lock_release(harness, monkeypatch, failure):
    h = harness
    h.failure = failure
    original_close = noise_runtime_observations.RuntimeObservations.close
    closed = []

    async def close(owner):
        assert h.runtimes[0]._state == "OPEN" and h.shared.held
        assert h.shared.closed == ["ACTIVE"]
        assert runtime_record(h.case.path)["phase"] == ("CLEAN" if failure is None else "FATAL")
        with pytest.raises(ValueError, match="PAPER_PROFILE_ALREADY_RUNNING"):
            with paper_runtime.profile_writer_lock(h.case.base, h.case.profile["profile_id"]):
                pytest.fail("Profile writer released before REST journal close")
        report = await original_close(owner)
        closed.append(report)
        return report

    monkeypatch.setattr(noise_runtime_observations.RuntimeObservations, "close", close)
    if failure is None:
        result = await h.run()
        assert result["rest_evidence"] == closed[0]
    else:
        with pytest.raises((RuntimeError, ValueError), match="PAPER_WORKER_FAILED"):
            await h.run()
    assert len(closed) == 1 and closed[0]["artifact_verified"] is True
    assert closed[0]["evidence_incomplete"] is True  # Fake producers returned no REST responses.
    assert not h.shared.held and h.stop._engine is None


@pytest.mark.asyncio
async def test_repeated_cancellation_drains_rest_close_before_releasing_owner(harness, monkeypatch):
    h = harness
    original_close = noise_runtime_observations.RuntimeObservations.close
    entered, release = asyncio.Event(), asyncio.Event()
    closed = []

    async def close(owner):
        entered.set()
        await release.wait()
        assert h.shared.held and h.runtimes[0]._state == "OPEN"
        closed.append(await original_close(owner))
        return closed[-1]

    monkeypatch.setattr(noise_runtime_observations.RuntimeObservations, "close", close)
    task = asyncio.create_task(h.run())
    try:
        await asyncio.wait_for(entered.wait(), 20)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and h.shared.held
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and len(closed) == 1 and closed[0]["artifact_verified"]
    assert not h.shared.held and h.stop._engine is None
    assert runtime_record(h.case.path)["phase"] == "CLEAN"


@pytest.mark.asyncio
async def test_stop_during_rest_setup_does_not_start_or_resume_paper(harness, monkeypatch):
    h = harness
    original_init = noise_runtime_observations.RuntimeObservations.__init__
    original_control = NoisePaperSession.control
    controls = []

    def initialize_owner(owner, *args, **kwargs):
        original_init(owner, *args, **kwargs)
        h.stop.request("SIGNAL_SIGTERM")

    def control(session, action, **kwargs):
        controls.append(action)
        return original_control(session, action, **kwargs)

    monkeypatch.setattr(noise_runtime_observations.RuntimeObservations, "__init__", initialize_owner)
    monkeypatch.setattr(NoisePaperSession, "control", control)
    before = read(h.case)
    result = await h.run(start_paper=True)
    assert result["phase"] == "CLEAN" and result["reason"] == "SIGNAL_SIGTERM"
    assert controls == ["stop"] and h.captures == h.started == h.shared.calls == []
    assert result["rest_evidence"]["artifact_verified"] is True
    assert read(h.case, as_of=h.now)["cash"] == before["cash"]
    assert not h.shared.held and h.stop._engine is None


@pytest.mark.asyncio
async def test_stop_requested_before_run_has_no_profile_broker_or_capture_effect(harness):
    h = harness
    before = h.case.path.read_bytes()
    h.stop.request("SIGNAL_SIGINT")
    result = await h.run(start_paper=True)
    assert result == {"status": "NOT_STARTED", "reason": "SIGNAL_SIGINT", "runtime_activated": False}
    assert h.case.path.read_bytes() == before
    assert h.scopes == h.owners == h.captures == h.shared.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["wrong_day", "before_open", "closed", "kill", "guardian", "source"])
async def test_preflight_failure_prevents_broker_reads_and_boot_mutation(harness, monkeypatch, condition):
    h = harness
    if condition in {"wrong_day", "before_open", "closed"}:
        context = process.load_inputs(h.case.options["inputs_base"], h.case.options["inputs_id"],
            history_base=h.case.options["history_base"], actions_base=h.case.options["actions_base"], as_of=h.now).context()
        at = {"wrong_day": h.now + timedelta(days=1), "before_open": context.opening + timedelta(minutes=14),
              "closed": context.closing}[condition]
        monkeypatch.setattr(process, "utcnow", lambda: at)
    elif condition == "kill":
        with opened(h.case) as session:
            p = PaperPortfolio(session.config, session.store.load(), observe_directional=False)
            NoisePaperSession(p, session.store, **h.case.options, as_of=h.now).control("kill", as_of=h.now)
    elif condition == "source":
        # Preserve the shared source fixture: only this caller's explicit source map changes.
        bad = h.case.base.parent / "bad_source.py"
        bad.write_bytes(b"VERSION = 2\n")
        h.case.source_paths = {"fixture.py": bad}
    else:
        h.failure = "guardian"
    before = h.case.path.read_bytes()
    with pytest.raises((ValueError, RuntimeError)):
        await h.run(start_paper=True)
    assert h.case.path.read_bytes() == before
    assert h.shared.calls == h.owners == h.captures == []
    assert runtime_record(h.case.path)["phase"] == "CLEAN"
    assert not (h.case.path.parent / "boots").exists()


@pytest.mark.asyncio
async def test_kill_remains_latched_when_observation_starts_paused(harness):
    h = harness
    with opened(h.case) as session:
        p = PaperPortfolio(session.config, session.store.load(), observe_directional=False)
        NoisePaperSession(p, session.store, **h.case.options, as_of=h.now).control("kill", as_of=h.now)
    result = await h.run(start_paper=False)
    assert result["phase"] == "CLEAN" and h.started == [(False, True)]
    assert read(h.case, as_of=h.now)["kill_level"] == 2


def fake_signals(monkeypatch):
    previous = {signal.SIGINT: object(), signal.SIGTERM: object()}
    handlers, installed = dict(previous), []
    def install(signum, handler):
        old = handlers[signum]
        handlers[signum] = handler
        installed.append((signum, handler))
        return old
    monkeypatch.setattr(process.signal, "getsignal", lambda signum: handlers[signum])
    monkeypatch.setattr(process.signal, "signal", install)
    return previous, handlers, installed


def test_signal_wrapper_repeated_fake_term_int_requests_cooperative_stop_without_cancel(monkeypatch):
    previous, handlers, _ = fake_signals(monkeypatch)
    state = SimpleNamespace(stopping=False)
    seen = []
    async def operation(stop):
        stop.bind(state)
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        handlers[signal.SIGINT](signal.SIGINT, None)
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        await asyncio.sleep(0)
        assert not asyncio.current_task().cancelling()
        seen.append(stop)
        return {"stopped": state.stopping, "reason": stop.reason}
    result = process.run_noise_cli(operation)
    assert result == {"stopped": True, "reason": "SIGNAL_SIGTERM"}
    assert handlers == previous and seen[0]._engine is None


def test_fake_signal_during_handler_setup_skips_operation_and_restores(monkeypatch):
    previous, handlers, _ = fake_signals(monkeypatch)
    original = process.signal.signal
    def signal_during_setup(signum, handler):
        result = original(signum, handler)
        if signum == signal.SIGTERM and callable(handler):
            handler(signum, None)
        return result
    monkeypatch.setattr(process.signal, "signal", signal_during_setup)
    async def forbidden(stop):
        pytest.fail("Preexisting termination constructed operation")
    result = process.run_noise_cli(forbidden)
    assert result["status"] == "NOT_STARTED" and handlers == previous


def test_signal_wrapper_restores_after_failure_and_preserves_replacement_handler(monkeypatch):
    previous, handlers, _ = fake_signals(monkeypatch)
    replacement = object()
    async def operation(stop):
        handlers[signal.SIGINT] = replacement
        raise ValueError("synthetic")
    with pytest.raises(ValueError, match="synthetic"):
        process.run_noise_cli(operation)
    assert handlers[signal.SIGINT] is replacement and handlers[signal.SIGTERM] is previous[signal.SIGTERM]


@pytest.mark.asyncio
async def test_stop_after_guardian_join_releases_owner_without_starting_boot(harness):
    h = harness
    h.failure = "stop_after_join"
    before = h.case.path.read_bytes()
    result = await h.run(start_paper=True)
    assert result == {"status": "NOT_STARTED", "reason": "SIGNAL_SIGTERM", "runtime_activated": False}
    assert h.case.path.read_bytes() == before and not h.shared.held
    assert h.owners == h.captures == h.shared.calls == []
    assert h.scopes == ["enter", "exit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"shared_broker_root": None}, {"shared_broker_root": "relative"},
    {"capture_root": "relative"}, {"capture_root": "/tmp/../unsafe"},
    {"start_paper": 1}, {"stop": object()},
])
async def test_invalid_process_options_rejected_before_loading_inputs_or_profile(monkeypatch, change):
    monkeypatch.setattr(process, "load_inputs", lambda *a, **kw: pytest.fail("Invalid options loaded raw inputs"))
    monkeypatch.setattr(process, "open_profile", lambda *a, **kw: pytest.fail("Invalid options opened profile"))
    options = dict(credential_settings=object(), noise_options={}, shared_broker_root="/tmp/synthetic-shared",
                   capture_root="/tmp/synthetic-capture", **{})
    options.update(change)
    with pytest.raises(ValueError):
        await process.run_noise_profile("/tmp/unused-profiles", "unused", **options)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["clock", "cancel", "closed"])
async def test_deadline_supervisor_stops_engine_on_clock_failure_cancel_or_close(monkeypatch, failure):
    now = datetime.now().astimezone()
    stop = process.NoiseProcessStop()
    engine = SimpleNamespace(stopping=False)
    stop.bind(engine)
    if failure == "clock":
        def broken():
            raise RuntimeError("synthetic-clock")
        monkeypatch.setattr(process, "utcnow", broken)
        with pytest.raises(RuntimeError, match="synthetic-clock"):
            await process._watch_close(stop, now)
        assert stop.reason == "SUPERVISOR_FAILED"
    elif failure == "closed":
        monkeypatch.setattr(process, "utcnow", lambda: now)
        await process._watch_close(stop, now)
        assert stop.reason == "MARKET_CLOSE"
    else:
        monkeypatch.setattr(process, "utcnow", lambda: now)
        entered = asyncio.Event()
        async def blocked(delay):
            entered.set()
            await asyncio.Future()
        monkeypatch.setattr(process.asyncio, "sleep", blocked)
        task = asyncio.create_task(process._watch_close(stop, now + timedelta(minutes=1)))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stop.reason == "SUPERVISOR_FAILED"
    assert engine.stopping is True
