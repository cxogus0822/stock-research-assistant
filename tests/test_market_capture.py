import asyncio
import copy
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from backend.app.config import Settings
from backend.app.engine import TradingEngine
from backend.app.market_capture import MarketCapture
from backend.app.storage import Store

NOW = datetime(2026, 9, 23, 13, 30, tzinfo=timezone.utc)


class Clock:
    at = NOW
    mono = 100.0


class Journal:
    def __init__(self, *args, **kwargs):
        self.rows = []
        self.state = "RUNNING"
        self.reason = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()
        self.block = False
        self.fail = False
        self.init = kwargs

    def record_message(self, payload, at, mono):
        self.entered.set()
        if self.block:
            assert self.release.wait(3), "test did not release writer"
        if self.fail:
            raise OSError("PRIVATE_DISK_ERROR")
        self.rows.append(("message", payload, at, mono))
        return True

    def record_status(self, payload, at, mono):
        self.rows.append(("status", payload, at, mono))
        return True

    def snapshot(self):
        return {"status": self.state, "reason": self.reason, "count": len(self.rows)}

    def finish(self, reason, now, **kwargs):
        self.reason = reason
        self.state = "FAILED" if reason in {"BACKPRESSURE", "IO_ERROR"} else "STOPPED"
        self.done.set()
        return self.snapshot()


def setup_capture(tmp_path, *, clock=None, journal=None, queue_limit=5, options=None, factory=None):
    clock = clock or Clock()
    journal = journal or Journal()
    path = tmp_path / "control.json"
    options = options or dict(
        version=1,
        enabled=True,
        not_before=NOW.isoformat(),
        deadline=(NOW + timedelta(minutes=1)).isoformat(),
    )
    path.write_text(json.dumps(options), encoding="utf-8")
    capture = MarketCapture(
        path,
        tmp_path / "runs",
        symbols=["SOXL"],
        code_files={},
        clock=lambda: clock.at,
        monotonic=lambda: clock.mono,
        factory=factory or (lambda *args, **kwargs: journal),
        sanitizer=lambda msg, symbols: copy.deepcopy(msg),
        queue_limit=queue_limit,
    )
    return capture, journal, clock


def test_queue_owned_projection_and_arrival_clocks_before_writer_delay(tmp_path):
    journal = Journal()
    journal.block = True
    capture, _, clock = setup_capture(tmp_path, journal=journal)
    original = {"data": {"price": 100}}
    capture.message(original)
    assert journal.entered.wait(1)
    original["data"]["price"] = 999
    clock.at += timedelta(seconds=5)
    clock.mono += 5
    journal.release.set()
    result = capture.close()
    assert journal.rows == [("message", {"data": {"price": 100}}, NOW, 100.0)]
    assert result["callback_capture"]["discarded"] == 0


def test_reconnect_and_messages_share_writer_order(tmp_path):
    capture, journal, _ = setup_capture(tmp_path)
    capture.status("DISCONNECTED")
    capture.status("RECONNECTING")
    capture.status("CONNECTED")
    capture.message({"data": 1})
    capture.close()
    assert [(row[0], row[1]) for row in journal.rows] == [
        ("status", "DISCONNECTED"),
        ("status", "RECONNECTING"),
        ("status", "CONNECTED"),
        ("message", {"data": 1}),
    ]


def test_backpressure_fails_capture_without_blocking_caller(tmp_path):
    journal = Journal()
    journal.block = True
    capture, _, _ = setup_capture(tmp_path, journal=journal, queue_limit=1)
    capture.message({"n": 1})
    assert journal.entered.wait(1)
    capture.message({"n": 2})
    capture.message({"n": 3})
    journal.release.set()
    result = capture.close()
    assert result["status"] == "FAILED" and result["reason"] == "BACKPRESSURE"
    assert result["callback_capture"] == dict(enqueued=2, discarded=2, ignored=0)
    assert [x[1] for x in journal.rows] == [{"n": 1}]


def test_deadline_drains_predeadline_arrivals_and_never_accepts_late_callback(tmp_path):
    journal = Journal()
    journal.block = True
    capture, _, clock = setup_capture(tmp_path, journal=journal)
    capture.message({"n": 1})
    assert journal.entered.wait(1)
    capture.message({"n": 2})
    clock.at += timedelta(minutes=2)
    clock.mono += 120
    capture.message({"n": 3})
    journal.release.set()
    assert journal.done.wait(1)
    result = capture.close()
    assert [x[1] for x in journal.rows] == [{"n": 1}, {"n": 2}]
    assert result["reason"] == "DEADLINE"
    assert result["callback_capture"]["discarded"] == 0


def test_prior_backpressure_remains_failed_after_deadline(tmp_path):
    journal = Journal()
    journal.block = True
    capture, _, clock = setup_capture(tmp_path, journal=journal, queue_limit=1)
    capture.message({"n": 1})
    assert journal.entered.wait(1)
    capture.message({"n": 2})
    capture.message({"n": 3})
    clock.at += timedelta(minutes=2)
    clock.mono += 120
    journal.release.set()
    result = capture.close()
    assert result["status"] == "FAILED" and result["reason"] == "BACKPRESSURE"


def test_disk_error_counts_inflight_loss_and_hides_exception(tmp_path):
    journal = Journal()
    journal.fail = True
    capture, _, _ = setup_capture(tmp_path, journal=journal)
    capture.message({"n": 1})
    assert journal.done.wait(1)
    result = capture.close()
    assert result["status"] == "FAILED" and result["callback_capture"]["discarded"] == 1
    assert "PRIVATE" not in json.dumps(result)


def test_deadline_without_messages_and_wall_clock_rollback(tmp_path):
    capture, journal, clock = setup_capture(tmp_path)
    clock.at -= timedelta(hours=1)
    clock.mono += 61
    assert journal.done.wait(1)
    result = capture.close()
    assert result["reason"] == "DEADLINE" and journal.rows == []


@pytest.mark.parametrize(
    "edit",
    [
        {"version": True},
        {"enabled": "true"},
        {"not_before": "bad"},
        {"deadline": "2026-09-23T16:00:00"},
        {"deadline": (NOW + timedelta(hours=6)).isoformat()},
        {"secret": "do-not-copy"},
    ],
)
def test_invalid_control_creates_no_journal(tmp_path, edit):
    options = dict(
        version=1, enabled=True, not_before=NOW.isoformat(), deadline=(NOW + timedelta(minutes=1)).isoformat()
    )
    options.update(edit)
    calls = []
    capture, _, _ = setup_capture(tmp_path, options=options, factory=lambda *a, **k: calls.append(k))
    assert calls == [] and capture.snapshot()["status"] == "FAILED"
    assert "do-not-copy" not in json.dumps(capture.snapshot())


@pytest.mark.parametrize("offset", [-1, 61])
def test_outside_fixed_window_does_not_start(tmp_path, offset):
    clock = Clock()
    clock.at = NOW + timedelta(seconds=offset)
    calls = []
    capture, _, _ = setup_capture(tmp_path, clock=clock, factory=lambda *a, **k: calls.append(k))
    assert calls == [] and capture.snapshot()["reason"] == "OUTSIDE_CAPTURE_WINDOW"


def test_engine_callback_failure_keeps_original_feed_event_and_state():
    class Broken:
        def message(self, _):
            raise OSError("PRIVATE")

    async def check():
        engine = TradingEngine(Settings(_env_file=None, data_source="demo"), Store("sqlite:///:memory:"))
        engine.market_capture = Broken()
        before = (engine.s["running"], engine.s["paused"])
        msg = {"topic": "trade:us:SOXL", "data": {"price": 10}}
        await engine.queue_stream_message(msg)
        kind, got = await engine.queue.get()
        assert kind == "message" and got is msg
        assert before == (engine.s["running"], engine.s["paused"])
        assert engine.s["market_journal"]["reason"] == "CAPTURE_CALLBACK_FAILED"

    asyncio.run(check())


def test_control_access_error_is_isolated(monkeypatch, tmp_path):
    from pathlib import Path

    def denied(_):
        raise PermissionError("PRIVATE")

    monkeypatch.setattr(Path, "exists", denied)
    capture = MarketCapture(tmp_path / "control.json", tmp_path / "runs", symbols=["SOXL"], code_files={})
    assert capture.snapshot()["reason"] == "CAPTURE_SETUP_FAILED"
    capture.message({"data": 1})
    assert capture.snapshot()["callback_capture"]["enqueued"] == 0


def test_thread_start_failure_stops_accepting(monkeypatch, tmp_path):
    def cannot_start(_):
        raise RuntimeError("PRIVATE")

    monkeypatch.setattr(threading.Thread, "start", cannot_start)
    capture, _, _ = setup_capture(tmp_path)
    capture.message({"data": 1})
    assert capture.snapshot()["reason"] == "CAPTURE_SETUP_FAILED"
    assert capture.snapshot()["callback_capture"]["enqueued"] == 0
    assert capture.close()["reason"] == "CAPTURE_SETUP_FAILED"


def test_real_writer_roundtrip_and_restart_keep_distinct_archives(tmp_path):
    from pathlib import Path

    from backend.app.market_journal import verify_completed_journal

    clock = Clock()
    source = tmp_path / "source.py"
    source.write_text("# source snapshot\n", encoding="utf-8")
    control = tmp_path / "control.json"
    control.write_text(
        json.dumps(
            dict(
                version=1,
                enabled=True,
                not_before=NOW.isoformat(),
                deadline=(NOW + timedelta(minutes=1)).isoformat(),
            )
        ),
        encoding="utf-8",
    )
    runs = []
    for _ in range(2):
        capture = MarketCapture(
            control,
            tmp_path / "runs",
            symbols=["SOXL"],
            code_files={"source.py": source},
            clock=lambda: clock.at,
            monotonic=lambda: clock.mono,
        )
        assert capture.snapshot()["status"] == "RUNNING"
        capture.status("CONNECTED")
        capture.message({"topic": "personal:order:PRIVATE", "data": {"secret": "SECRET"}})
        capture.message(
            {"topic": "trade:us:SOXL", "data": dict(timestamp=NOW.isoformat(), price=10, volume=5)}
        )
        final = capture.close()
        assert final["status"] == "STOPPED" and final["callback_capture"]["ignored"] == 1
        path = Path(final["path"])
        verified = verify_completed_journal(path)
        assert verified["verified"] and verified["events"] == 2 and verified["messages"] == 1
        assert not verified["execution_verified"] and not verified["market_feed_complete"]
        assert "SECRET" not in (path / "events.jsonl").read_text(encoding="utf-8")
        runs.append(path)
    assert runs[0] != runs[1]
    assert verify_completed_journal(runs[0])["events"] == 2


def test_engine_captures_before_waiting_on_main_event_queue():
    class Capture:
        def __init__(self):
            self.seen = []

        def message(self, msg):
            self.seen.append(msg)

    async def check():
        engine = TradingEngine(Settings(_env_file=None, data_source="demo"), Store("sqlite:///:memory:"))
        recorder = Capture()
        engine.market_capture = recorder
        engine.queue = asyncio.Queue(maxsize=1)
        await engine.queue.put(("busy", None))
        msg = {"topic": "trade:us:SOXL"}
        task = asyncio.create_task(engine.queue_stream_message(msg))
        await asyncio.sleep(0)
        assert recorder.seen == [msg] and not task.done()
        await engine.queue.get()
        await task
        assert (await engine.queue.get())[1] is msg

    asyncio.run(check())
