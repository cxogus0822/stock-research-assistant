"""Exercise the observer loop with virtual time; no socket binding or HTTP."""

import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.app.runtime_observation import failed_sample, verify_completed_run
from scripts import observe_runtime as observer

T = datetime(2026, 9, 23, 13, 30, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.elapsed = 0.0
        self.wall_offset = 0.0
        self.reads = []
        self.sleeps = []
        self.timeouts = []

    def now(self):
        return T + timedelta(seconds=self.elapsed + self.wall_offset)


class FakeSocket:
    def __init__(self):
        self.closed = False

    def setsockopt(self, *_):
        pass

    def bind(self, *_):
        pass

    def close(self):
        self.closed = True


def execute(tmp_path, monkeypatch, *, end_seconds, on_sleep=None, on_read=None, lock_factory=FakeSocket):
    clock = Clock()
    lock = lock_factory()
    root = tmp_path / "observation"

    def sleep(seconds):
        clock.sleeps.append(seconds)
        if on_sleep:
            on_sleep(clock, seconds, root)
        else:
            clock.elapsed += seconds

    def read(timeout):
        clock.reads.append(clock.elapsed)
        clock.timeouts.append(timeout)
        if on_read:
            on_read(clock)
        return failed_sample(clock.now(), "API_UNAVAILABLE")

    monkeypatch.setattr(observer, "ROOT", root)
    monkeypatch.setattr(observer, "now", clock.now)
    monkeypatch.setattr(observer, "time", SimpleNamespace(monotonic=lambda: clock.elapsed, sleep=sleep))
    monkeypatch.setattr(observer.socket, "socket", lambda: lock)
    monkeypatch.setattr(observer, "read_sample", read)
    monkeypatch.setattr(
        sys, "argv", ["observe_runtime", "--until", (T + timedelta(seconds=end_seconds)).isoformat()]
    )
    observer.main()
    result = json.loads((root / "latest.json").read_bytes())
    run = root / result["run"]
    assert lock.closed
    assert verify_completed_run(run) == result
    return clock, result, run


def test_sleep_resume_skips_missed_polls_instead_of_a_catchup_burst(tmp_path, monkeypatch):
    def suspend(clock, seconds, root):
        clock.elapsed += 300 if len(clock.sleeps) == 1 else seconds

    clock, result, _ = execute(tmp_path, monkeypatch, end_seconds=310, on_sleep=suspend)
    assert clock.reads == [0, 300, 305]
    assert result["sample_count"] == 3
    assert result["long_poll_gaps"] == 1 and result["max_poll_gap_seconds"] == 300
    assert result["poll_gap_clock"] == "monotonic"
    assert result["status"] == "COMPLETED"


def test_long_request_delay_does_not_manufacture_catchup_samples(tmp_path, monkeypatch):
    def delayed_first(clock):
        if len(clock.reads) == 1:
            clock.elapsed += 27

    clock, result, _ = execute(tmp_path, monkeypatch, end_seconds=40, on_read=delayed_first)
    assert clock.reads == [0, 32, 37]
    assert result["sample_count"] == 3
    assert result["first_received_at"] == (T + timedelta(seconds=27)).isoformat()


def test_response_finishing_after_deadline_is_discarded_and_recorded(tmp_path, monkeypatch):
    def delayed(clock):
        clock.elapsed += 12

    clock, result, run = execute(tmp_path, monkeypatch, end_seconds=10, on_read=delayed)
    assert clock.reads == [0]
    assert clock.timeouts == [4]
    assert result["sample_count"] == 0 and result["discarded_late_samples"] == 1
    assert (run / "samples.jsonl").read_bytes() == b""
    assert result["completion_reason"] == "UTC_DEADLINE"


def test_backwards_wall_clock_cannot_extend_monotonic_budget(tmp_path, monkeypatch):
    def adjust_clock(clock, seconds, root):
        clock.elapsed += seconds
        if len(clock.sleeps) == 1:
            clock.wall_offset = -30

    clock, result, _ = execute(tmp_path, monkeypatch, end_seconds=15, on_sleep=adjust_clock)
    assert clock.reads == [0, 5, 10]
    assert clock.elapsed == 15
    assert result["wall_clock_backwards_count"] == 1
    assert result["max_poll_gap_seconds"] == 5
    assert result["completion_reason"] == "MONOTONIC_BUDGET"


def test_stop_request_closes_run_with_a_verifiable_boundary(tmp_path, monkeypatch):
    def stop(clock, seconds, root):
        current = json.loads((root / "latest.json").read_bytes())
        (root / current["run"] / "stop.request").touch()
        clock.elapsed += seconds

    clock, result, run = execute(tmp_path, monkeypatch, end_seconds=15, on_sleep=stop)
    assert clock.reads == [0]
    assert result["status"] == "STOPPED" and result["completion_reason"] == "STOP_REQUEST"
    assert (run / "seal.json").exists()
    assert len(list((run / "code").rglob("*.py"))) == 2


def test_completed_run_verifier_rejects_tail_deleted_after_close(tmp_path, monkeypatch):
    _, result, run = execute(tmp_path, monkeypatch, end_seconds=10)
    assert result["sample_count"] == 2
    lines = (run / "samples.jsonl").read_bytes().splitlines(keepends=True)
    (run / "samples.jsonl").write_bytes(lines[0])
    with pytest.raises(ValueError, match="OBSERVATION_SEAL_MISMATCH"):
        verify_completed_run(run)


def test_completed_run_verifier_rejects_changed_archived_source(tmp_path, monkeypatch):
    _, _, run = execute(tmp_path, monkeypatch, end_seconds=10)
    source = next((run / "code").rglob("*.py"))
    source.write_bytes(b"changed source snapshot")
    with pytest.raises(ValueError, match="OBSERVATION_CODE_SNAPSHOT_CHANGED"):
        verify_completed_run(run)


def test_full_regular_session_fits_explicit_budget(tmp_path, monkeypatch):
    def pass_session(clock, seconds, root):
        clock.elapsed += 7 * 3600

    _, result, _ = execute(tmp_path, monkeypatch, end_seconds=7 * 3600, on_sleep=pass_session)
    assert result["status"] == "COMPLETED" and result["sample_count"] == 1
    assert result["paper_execution_sessions_verified"] == 0


def test_deadline_cannot_exceed_twelve_hours(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="DEADLINE_MUST_BE_WITHIN_TWELVE_HOURS"):
        execute(tmp_path, monkeypatch, end_seconds=12 * 3600 + 1)
    assert not (tmp_path / "observation").exists()


@pytest.mark.parametrize("signal_name", ["SIGINT", "SIGTERM"])
def test_signal_closes_and_seals_run_then_restores_handlers(tmp_path, monkeypatch, signal_name):
    previous = {observer.signal.SIGINT: object(), observer.signal.SIGTERM: object()}
    handlers = previous.copy()

    def install(signum, handler):
        old = handlers[signum]
        handlers[signum] = handler
        return old

    def stop(clock, seconds, root):
        signum = getattr(observer.signal, signal_name)
        handlers[signum](signum, None)
        clock.elapsed += seconds

    monkeypatch.setattr(observer.signal, "signal", install)
    clock, result, run = execute(tmp_path, monkeypatch, end_seconds=15, on_sleep=stop)
    assert clock.reads == [0] and result["status"] == "STOPPED"
    assert result["completion_reason"] == "SIGNAL_" + signal_name
    assert handlers == previous and (run / "seal.json").exists()


def test_lock_bind_failure_closes_socket(tmp_path, monkeypatch):
    lock = FakeSocket()

    def occupied(*_):
        raise OSError("OBSERVER_ALREADY_RUNNING")

    lock.bind = occupied
    with pytest.raises(OSError, match="OBSERVER_ALREADY_RUNNING"):
        execute(tmp_path, monkeypatch, end_seconds=15, lock_factory=lambda: lock)
    assert lock.closed and not (tmp_path / "observation").exists()


def test_source_snapshots_do_not_depend_on_current_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _, _, run = execute(tmp_path, monkeypatch, end_seconds=10)
    assert (run / "code/scripts/observe_runtime.py").read_bytes() == (
        observer.PROJECT_ROOT / "scripts/observe_runtime.py"
    ).read_bytes()


@pytest.mark.parametrize("windows_paths", [False, True])
def test_legacy_protocol_two_seal_still_verifies(tmp_path, monkeypatch, windows_paths):
    from backend.app.runtime_observation import canonical, final_seal, summarize

    _, result, run = execute(tmp_path, monkeypatch, end_seconds=10)
    protocol = json.loads((run / "protocol.json").read_bytes())
    protocol["schema_version"] = 2
    protocol.pop("summary_schema_version")
    if windows_paths:
        protocol["code_sha256"] = {name.replace("/", "\\"): value
                                   for name, value in protocol["code_sha256"].items()}
    rows = [json.loads(line) for line in (run / "samples.jsonl").read_bytes().splitlines()]
    samples = [row["sample"] for row in rows]
    legacy = summarize(samples, protocol["interval_seconds"], schema_version=1)
    for key in ("status", "completion_reason", "run", "finished_at", "deadline", "discarded_late_samples"):
        legacy[key] = result[key]
    protocol_raw = (canonical(protocol) + "\n").encode()
    result_raw = (canonical(legacy) + "\n").encode()
    (run / "protocol.json").write_bytes(protocol_raw)
    (run / "result.json").write_bytes(result_raw)
    (run / "seal.json").write_text(
        canonical(final_seal(protocol_raw, len(rows), rows[-1]["sha256"], result_raw)) + "\n",
        encoding="utf-8",
    )
    assert verify_completed_run(run) == legacy
