"""Adapter-only contracts: synthetic collectors/owner, no broker or filesystem I/O."""
import asyncio
import sys
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.app import paper_noise_engine as bridge
from backend.app.domain import iso, timestamp
from tests.test_noise_toss_history_contract import page
from tests.test_noise_toss_parser import candle


class FakeAttempt:
    def __init__(self, owner, kind):
        self.owner, self.kind = owner, kind
        self.captures, self.terminal, self.fail_calls = [], None, []

    async def candle(self, value):
        self.owner.events.append("capture")
        self.captures.append(deepcopy(value))
        if self.owner.capture_fails:
            self.owner.available = False
            raise OSError("synthetic receipt failure")
        self.owner.events.append("ack")

    action = candle

    async def publish(self, function, *args, **kwargs):
        self.owner.events.append("publish")
        archived = function(*args, **kwargs)
        self.terminal = dict(status="ARCHIVED", archive_id=archived.archive_id)
        if self.owner.cancel_after_archive:
            raise asyncio.CancelledError
        return archived

    async def fail(self, *, status, stage, code):
        self.fail_calls.append((status, stage, code))
        if self.terminal is None:
            self.terminal = dict(status=status, stage=stage, code=code)


class FakeOwner:
    def __init__(self, adapter):
        runtime = adapter.engine.s["paper_runtime"]
        self.binding = adapter.binding
        self.identity = dict(profile_id=runtime["profile_id"], profile_sha256=runtime["profile_sha256"],
                             boot_id=runtime["active_boot_id"], boot_sha256="e" * 64)
        self.closing = adapter.session.context.closing
        self.available = True
        self.begin_fails = self.capture_fails = self.cancel_after_archive = False
        self.attempts, self.events, self.requests = [], [], []

    async def begin(self, kind, **kwargs):
        self.events.append("begin")
        self.requests.append((kind, deepcopy(kwargs)))
        if self.begin_fails:
            self.available = False
            raise OSError("synthetic begin quota failure")
        attempt = FakeAttempt(self, kind)
        self.attempts.append(attempt)
        return attempt


@pytest.fixture
def harness(monkeypatch, tmp_path):
    now = timestamp("2026-10-26T14:00:17+00:00")
    binding = dict(inputs_archive_id="a" * 64, context_sha256="b" * 64, day="2026-10-26")
    context = SimpleNamespace(symbol="SOXL", day=binding["day"],
        opening=timestamp("2026-10-26T13:30:00+00:00"), closing=timestamp("2026-10-26T20:00:00+00:00"))
    state = dict(paper_profile_id="noise-test", untouched={"cash": 1234}, paper_runtime=dict(
        phase="ACTIVE", profile_id="noise-test", profile_sha256="c" * 64, active_boot_id="d" * 32))
    engine = SimpleNamespace(s=state, client=object(), stopping=False, queue=asyncio.Queue(), p=object(), db=object())
    monkeypatch.setattr(bridge, "NoisePaperSession", lambda *a, **kw: SimpleNamespace(context=context, binding=binding))
    adapter = bridge.NoiseEngineAdapter(engine, dict(history_base=tmp_path, actions_base=tmp_path), as_of=now)
    monkeypatch.setitem(sys.modules, "backend.app.noise_runtime_observations", SimpleNamespace(RuntimeObservations=FakeOwner))
    owner = FakeOwner(adapter)
    monkeypatch.setattr(bridge, "utcnow", lambda: now)
    sleeps = []
    async def sleep(seconds):
        sleeps.append(seconds)
        raise asyncio.CancelledError
    monkeypatch.setattr(bridge.asyncio, "sleep", sleep)
    def archive(*args, **kwargs):
        return SimpleNamespace(archive_id="f" * 64, report=lambda: {"complete": True})
    monkeypatch.setattr(bridge, "publish_toss_history", archive)
    monkeypatch.setattr(bridge, "publish_actions", archive)
    async def direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(bridge, "_publish_in_thread", direct)
    return SimpleNamespace(adapter=adapter, owner=owner, engine=engine, now=now, sleeps=sleeps)


def collect_result(kind, now):
    if kind == "prefix":
        return {"captures": [], "report": {"as_of": iso(now - timedelta(seconds=2))}}
    return dict(completed_at=iso(now - timedelta(seconds=2)), nyse_pages=[], nyse_recheck=None,
                yahoo_capture=(b"yahoo", {}), issuer_capture=(b"issuer", {}))


async def poll(h, kind):
    with pytest.raises(asyncio.CancelledError):
        await getattr(h.adapter, "poll_" + kind)()


@pytest.mark.parametrize("field", ["owner_type", "profile_id", "profile_sha256", "boot_id", "binding", "closing", "phase", "unavailable"])
def test_attach_rejects_wrong_identity_without_mutating_adapter(harness, field):
    h = harness
    if field == "owner_type":
        owner = object()
    else:
        owner = h.owner
        if field in {"profile_id", "profile_sha256", "boot_id"}:
            owner.identity[field] = "wrong"
        elif field == "binding":
            owner.binding["context_sha256"] = "0" * 64
        elif field == "closing":
            owner.closing += timedelta(minutes=1)
        elif field == "phase":
            h.engine.s["paper_runtime"]["phase"] = "CLEAN"
        else:
            owner.available = False
    with pytest.raises(ValueError, match="PAPER_NOISE_OBSERVATIONS_"):
        h.adapter.attach_observations(owner)
    assert h.adapter._observations is None


def test_attach_is_once_and_pre_producer_only(harness):
    h = harness
    h.adapter.attach_observations(h.owner)
    with pytest.raises(ValueError, match="PAPER_NOISE_OBSERVATIONS_INVALID"):
        h.adapter.attach_observations(h.owner)
    h.adapter._observations = None
    h.adapter._producers_started = True
    with pytest.raises(ValueError, match="PAPER_NOISE_OBSERVATIONS_INVALID"):
        h.adapter.attach_observations(h.owner)


@pytest.mark.parametrize("kind", ["prefix", "actions"])
async def test_owned_collect_ack_publish_queue_preserves_account_and_original_cutoff(harness, monkeypatch, kind):
    h = harness
    h.adapter.attach_observations(h.owner)
    before = deepcopy(h.engine.s)
    supplied, published = [], []
    async def collect(*args, **kwargs):
        h.owner.events.append("collect")
        supplied.append(kwargs)
        await kwargs["on_capture"]({"raw": b"synthetic returned body"})
        assert h.owner.events[-1] == "ack"
        return collect_result(kind, h.now)
    def publish(*args, **kwargs):
        published.append(kwargs)
        return SimpleNamespace(archive_id="f" * 64, report=lambda: {"complete": True})
    monkeypatch.setattr(bridge, "collect_history" if kind == "prefix" else "collect_target_actions", collect)
    monkeypatch.setattr(bridge, "publish_toss_history" if kind == "prefix" else "publish_actions", publish)
    await poll(h, kind)
    assert h.owner.events == ["begin", "collect", "capture", "ack", "publish"]
    assert h.owner.requests[0][1]["attempt_number"] == 1
    assert h.owner.requests[0][1]["requested_at"] == h.now
    assert h.owner.attempts[0].terminal == {"status": "ARCHIVED", "archive_id": "f" * 64}
    assert published[0]["as_of"] == h.now - timedelta(seconds=2)
    assert h.engine.queue.get_nowait() == ("noise_" + kind, "f" * 64)
    assert h.engine.s == before and len(supplied) == 1


@pytest.mark.parametrize("kind", ["prefix", "actions"])
async def test_none_owner_preserves_collector_signature_and_delivery(harness, monkeypatch, kind):
    h = harness
    async def collect(*args, **kwargs):
        assert "on_capture" not in kwargs
        return collect_result(kind, h.now)
    monkeypatch.setattr(bridge, "collect_history" if kind == "prefix" else "collect_target_actions", collect)
    await poll(h, kind)
    assert h.engine.queue.get_nowait() == ("noise_" + kind, "f" * 64)
    assert h.owner.attempts == []


@pytest.mark.parametrize("kind", ["prefix", "actions"])
@pytest.mark.parametrize("failure", ["begin", "capture", "already_closed"])
async def test_unavailable_owner_blocks_further_gets_and_emits_one_failure(harness, monkeypatch, kind, failure):
    h = harness
    h.adapter.attach_observations(h.owner)
    h.owner.begin_fails = failure == "begin"
    h.owner.capture_fails = failure == "capture"
    if failure == "already_closed":
        h.owner.available = False
    calls, sleeps = [], []
    async def collect(*args, **kwargs):
        calls.append(1)
        await kwargs["on_capture"]({"raw": b"first response"})
        calls.append(2)  # A failed sink must prevent another GET.
        return collect_result(kind, h.now)
    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 4:
            raise asyncio.CancelledError
    monkeypatch.setattr(bridge, "collect_history" if kind == "prefix" else "collect_target_actions", collect)
    monkeypatch.setattr(bridge.asyncio, "sleep", sleep)
    await poll(h, kind)
    assert calls == ([1] if failure == "capture" else [])
    assert h.engine.queue.get_nowait() == ("noise_" + kind + "_failed", None)
    assert h.engine.queue.empty()
    assert len(h.owner.requests) == (0 if failure == "already_closed" else 1)
    if failure == "capture":
        assert h.owner.attempts[0].terminal["stage"] == "SAVE_CAPTURE"


@pytest.mark.parametrize("kind", ["prefix", "actions"])
async def test_archive_success_then_cancellation_keeps_terminal_id_without_queue(harness, monkeypatch, kind):
    h = harness
    h.adapter.attach_observations(h.owner)
    h.owner.cancel_after_archive = True
    async def collect(*args, **kwargs):
        return collect_result(kind, h.now)
    monkeypatch.setattr(bridge, "collect_history" if kind == "prefix" else "collect_target_actions", collect)
    await poll(h, kind)
    attempt = h.owner.attempts[0]
    assert attempt.terminal == {"status": "ARCHIVED", "archive_id": "f" * 64}
    assert attempt.fail_calls[-1] == ("CANCELLED", "PUBLISH", "CANCELLED")
    assert h.engine.queue.empty()


async def test_real_history_collector_retains_semantic_invalid_returned_raw_before_rejection(harness, monkeypatch):
    from backend.app import noise_toss_history as history
    h = harness
    h.adapter.attach_observations(h.owner)
    before = h.now.replace(second=0)
    capture = page([candle(before, openPrice="-1")], before=before, received=h.now, cursor=iso(before))
    calls = []
    async def candle_capture(*args, **kwargs):
        calls.append(1)
        return deepcopy(capture)
    h.engine.client = SimpleNamespace(candle_capture=candle_capture)
    monkeypatch.setattr(history, "utcnow", lambda: h.now)
    monkeypatch.setattr(bridge, "collect_history", history.collect_history)
    await poll(h, "prefix")
    assert calls == [1]
    attempt = h.owner.attempts[0]
    assert attempt.captures == [capture]
    assert attempt.terminal["status"] == "FAILED" and attempt.terminal["stage"] == "COLLECT"
    assert h.engine.queue.get_nowait() == ("noise_prefix_failed", None)


async def test_incomplete_archived_prefix_is_not_delivered_as_ready(harness, monkeypatch):
    h = harness
    h.adapter.attach_observations(h.owner)
    async def collect(*args, **kwargs):
        return collect_result("prefix", h.now)
    monkeypatch.setattr(bridge, "collect_history", collect)
    monkeypatch.setattr(bridge, "publish_toss_history", lambda *a, **kw: SimpleNamespace(
        archive_id="f" * 64, report=lambda: {"complete": False}))
    await poll(h, "prefix")
    assert h.owner.attempts[0].terminal["status"] == "ARCHIVED"
    assert h.engine.queue.get_nowait() == ("noise_prefix_failed", None)
    assert h.engine.queue.empty()


async def test_cancelled_collect_cannot_hide_terminal_disk_failure(harness, monkeypatch):
    h = harness
    h.adapter.attach_observations(h.owner)
    original = OSError("synthetic terminal write failure")
    async def collect(*args, **kwargs):
        h.owner.available = False
        async def fail(**_):
            raise original
        h.owner.attempts[0].fail = fail
        raise asyncio.CancelledError
    monkeypatch.setattr(bridge, "collect_history", collect)
    with pytest.raises(OSError) as raised:
        await h.adapter.poll_prefix()
    assert raised.value is original and h.engine.queue.empty()


@pytest.mark.parametrize("kind", ["prefix", "actions"])
async def test_cancelled_queue_preserves_already_archived_terminal(harness, monkeypatch, kind):
    h = harness
    h.adapter.attach_observations(h.owner)
    async def collect(*args, **kwargs):
        return collect_result(kind, h.now)
    async def put(value):
        raise asyncio.CancelledError
    monkeypatch.setattr(bridge, "collect_history" if kind == "prefix" else "collect_target_actions", collect)
    h.engine.queue = SimpleNamespace(put=put)
    await poll(h, kind)
    attempt = h.owner.attempts[0]
    assert attempt.terminal == {"status": "ARCHIVED", "archive_id": "f" * 64}
    assert attempt.fail_calls[-1] == ("CANCELLED", "QUEUE", "CANCELLED")
