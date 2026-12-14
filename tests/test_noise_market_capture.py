"""Synthetic clocks and local files only; no broker, WS socket or service."""
import json
import stat
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from backend.app import paper_noise_capture as noise
from backend.app.market_capture import MarketCapture
from backend.app.market_journal import JournalError, MarketJournal, verify_completed_journal
from backend.app.paper_noise_context import NoiseAreaContext
from tests.test_paper_noise_context import context_payload


def context_for(day="2026-10-26"):
    payload, _, values = context_payload(day)
    now = values["opening"] + timedelta(minutes=15)
    payload["schema_version"] = 2
    payload["action_evidence"] = dict(archive_id="1" * 64,
        policy="soxl-current-day-provider-observed-v1", evidence_sha256="2" * 64,
        evaluated_at=now.isoformat(), valid_until=(now + timedelta(minutes=15)).isoformat(),
        cash_adjustment_usd="0", split_ratio="1", scope="target_day",
        evidence_basis="provider_observed_target_day", all_actions_complete=False)
    for key in ("dividends", "splits"):
        payload[key]["source"].update(provider="NYSE-Yahoo-Direxion", dataset="provider-observed-target-day-v1",
                                     received_at=now.isoformat(), raw_sha256="1" * 64)
    return NoiseAreaContext(payload, as_of=now), now


@pytest.fixture
def context():
    return context_for()[0]


class Clock:
    def __init__(self, at):
        self.at, self.mono = at, 100.0

    def wall(self):
        return self.at

    def monotonic(self):
        return self.mono


def sources(tmp_path, count=1):
    result = {}
    for i in range(count):
        name = f"part{i:03d}.py"
        path = tmp_path / name
        path.write_text(f"# synthetic source {i}\n")
        result[name] = path
    return result


def control(tmp_path, start, deadline):
    path = tmp_path / "control.json"
    path.write_text(json.dumps(dict(version=1, enabled=True, not_before=start.isoformat(),
                                    deadline=deadline.isoformat())))
    return path


def settle(capture):
    capture._thread.join(timeout=2)
    assert not capture._thread.is_alive(), "synthetic deadline did not stop writer"
    return capture.close()


def test_generic_five_hour_default_still_rejects_noise_full_window(tmp_path, context):
    now = context.opening + timedelta(minutes=15)
    capture = MarketCapture(control(tmp_path, now, context.closing), tmp_path / "runs",
        symbols=["SOXL"], code_files=sources(tmp_path), clock=lambda: now, monotonic=lambda: 100.)
    assert capture.snapshot()["reason"] == "CAPTURE_SETUP_FAILED"
    assert not (tmp_path / "runs").exists()


def test_explicit_full_session_records_after_five_hours_and_verifies_at_close(tmp_path, context):
    clock = Clock(context.opening + timedelta(minutes=15))
    capture = noise.make_noise_capture(root=tmp_path / "captures", context=context,
        source_paths=sources(tmp_path), clock=clock.wall, monotonic=clock.monotonic)
    assert capture.snapshot()["status"] == "RUNNING"
    path = Path(capture.snapshot()["path"])
    protocol = json.loads((path / "protocol.json").read_bytes())
    assert protocol["duration_seconds"] == 6 * 3600 + 15 * 60
    capture.status("CONNECTED")
    clock.at += timedelta(hours=5, minutes=30)
    clock.mono += 5 * 3600 + 30 * 60
    capture.message({"topic": "trade:us:SOXL", "data": {
        "timestamp": clock.at.isoformat(), "price": "42.25", "volume": "3", "account": "PRIVATE"}})
    clock.at = context.closing
    clock.mono = 100. + protocol["duration_seconds"]
    final = settle(capture)
    checked = verify_completed_journal(path)
    assert final["status"] == "COMPLETE" and final["reason"] == "DEADLINE"
    assert checked["verified"] and checked["messages"] == 1
    assert checked["market_feed_complete"] is False and checked["execution_verified"] is False
    assert "PRIVATE" not in (path / "events.jsonl").read_text()
    rows = [json.loads(row) for row in (path / "events.jsonl").read_bytes().splitlines()]
    assert rows[-1]["received_at"] == (context.opening + timedelta(hours=5, minutes=45)).isoformat()
    assert rows[-1]["message"]["data"]["price"] == 42.25


@pytest.mark.parametrize("limit", [True, False, 0, -1, 23401, 86400, 23400., float("nan"), "23400"])
def test_explicit_duration_limit_is_bounded_before_control_io(tmp_path, limit):
    with pytest.raises(ValueError, match="^CAPTURE_DURATION_LIMIT_INVALID$"):
        MarketCapture(tmp_path / "absent", tmp_path / "runs", symbols=["SOXL"], code_files={},
                      max_duration_seconds=limit)
    assert list(tmp_path.iterdir()) == []


def test_explicit_cap_still_rejects_control_longer_than_six_and_half_hours(tmp_path, context):
    now = context.opening + timedelta(minutes=15)
    capture = MarketCapture(control(tmp_path, now, now + timedelta(seconds=23401)), tmp_path / "runs",
        symbols=["SOXL"], code_files=sources(tmp_path), clock=lambda: now,
        max_duration_seconds=23400)
    assert capture.snapshot()["reason"] == "CAPTURE_SETUP_FAILED"
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize("day,seconds", [("2026-11-27", 11700), ("2026-03-09", 22500)])
def test_calendar_early_close_and_dst_deadlines_are_preserved(tmp_path, day, seconds):
    context, now = context_for(day)
    capture = noise.make_noise_capture(root=tmp_path / "captures", context=context,
        source_paths=sources(tmp_path), clock=lambda: now, monotonic=lambda: 100.)
    try:
        protocol = json.loads((Path(capture.snapshot()["path"]) / "protocol.json").read_bytes())
        assert protocol["duration_seconds"] == seconds
        assert protocol["deadline"] == context.closing.isoformat()
    finally:
        capture.close()


def test_late_start_is_explicit_in_private_control_scope(tmp_path, context):
    now = context.opening + timedelta(hours=2)
    captures = tmp_path / "captures"
    capture = noise.make_noise_capture(root=captures, context=context,
        source_paths=sources(tmp_path), clock=lambda: now, monotonic=lambda: 100.)
    try:
        root = next(captures.iterdir())
        scope = json.loads((root / "scope.json").read_bytes())
        selected = json.loads((root / "control.json").read_bytes())
        assert scope["planned_start"] == (context.opening + timedelta(minutes=15)).isoformat()
        assert scope["requested_start"] == selected["not_before"] == now.isoformat()
        assert scope["deadline"] == selected["deadline"] == context.closing.isoformat()
        assert scope["context_sha256"] == context.sha256
        assert scope["capture_kind"] == "NORMALIZED_CALLBACK_ARRIVALS"
        assert scope["market_feed_complete"] is False and scope["execution_verified"] is False
        for path in (captures, root, root / "journals"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700
        for path in (root / "control.json", root / "scope.json"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        assert capture.close()["status"] == "STOPPED"


@pytest.mark.parametrize("when", ["preopen", "before_floor", "close", "after_close", "next_day", "naive"])
def test_noise_window_rejected_before_filesystem_creation(tmp_path, context, when):
    times = dict(preopen=context.opening - timedelta(seconds=1),
                 before_floor=context.opening + timedelta(minutes=14), close=context.closing,
                 after_close=context.closing + timedelta(seconds=1), next_day=context.closing + timedelta(days=1),
                 naive=context.opening.replace(tzinfo=None))
    root = tmp_path / "captures"
    with pytest.raises(noise.NoiseCaptureError):
        noise.make_noise_capture(root=root, context=context, source_paths=sources(tmp_path), clock=lambda: times[when])
    assert not root.exists()


def test_wrong_context_or_relative_root_cannot_open_capture(tmp_path, context):
    with pytest.raises(noise.NoiseCaptureError, match="CONTEXT_INVALID"):
        noise.make_noise_capture(root=tmp_path / "captures", context=object())
    with pytest.raises(noise.NoiseCaptureError, match="ROOT_INVALID"):
        noise.make_noise_capture(root="relative", context=context)
    assert list(tmp_path.iterdir()) == []


def test_symlink_root_is_rejected(tmp_path, context):
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(noise.NoiseCaptureError, match="SETUP_FAILED"):
        noise.make_noise_capture(root=link, context=context, source_paths=sources(tmp_path),
                                 clock=lambda: context.opening + timedelta(minutes=15))
    assert list(target.iterdir()) == []


def test_opener_restarts_use_distinct_exclusive_controls(tmp_path, context):
    paths = sources(tmp_path)
    kwargs = dict(root=tmp_path / "captures", context=context, source_paths=paths,
                  clock=lambda: context.opening + timedelta(minutes=15), monotonic=lambda: 100.)
    first = noise.make_noise_capture(**kwargs)
    first.close()
    old = {p: p.read_bytes() for p in kwargs["root"].rglob("*") if p.is_file()}
    second = noise.make_noise_capture(**kwargs)
    second.close()
    assert first.snapshot()["path"] != second.snapshot()["path"]
    assert all(p.read_bytes() == raw for p, raw in old.items())


def test_generic_source_limit_remains_32_and_noise_explicitly_accepts_96(tmp_path, context):
    paths = sources(tmp_path, 96)
    now = context.opening + timedelta(minutes=15)
    kwargs = dict(symbols=["SOXL"], deadline=context.closing, now=now, code_files=paths, monotonic_start=100.)
    with pytest.raises(JournalError, match="JOURNAL_SETUP_INVALID"):
        MarketJournal(tmp_path / "generic", **kwargs)
    assert not (tmp_path / "generic").exists()
    explicit = MarketJournal(tmp_path / "explicit", **kwargs, max_code_files=96)
    explicit.finish("ENGINE_STOPPED", now, monotonic_seconds=100.)
    assert verify_completed_journal(explicit.path)["verified"]
    assert len(json.loads((explicit.path / "protocol.json").read_bytes())["code_files"]) == 96


def test_default_noise_sources_are_the_complete_profile_list(monkeypatch, tmp_path, context):
    paths = sources(tmp_path, 50)
    monkeypatch.setattr(noise.paper_profile, "NOISE_SOURCE_FILES", tuple(paths))
    monkeypatch.setattr(noise.paper_profile, "ROOT", tmp_path)
    capture = noise.make_noise_capture(root=tmp_path / "captures", context=context,
        clock=lambda: context.opening + timedelta(minutes=15), monotonic=lambda: 100.)
    final = capture.close()
    path = Path(final["path"])
    assert verify_completed_journal(path)["verified"]
    assert {row["path"] for row in json.loads((path / "protocol.json").read_bytes())["code_files"]} == {
        "code/" + name for name in paths}


@pytest.mark.parametrize("limit", [True, 0, 97, 96., "96"])
def test_explicit_source_limit_cannot_be_widened_unbounded(tmp_path, context, limit):
    now = context.opening + timedelta(minutes=15)
    with pytest.raises(JournalError, match="JOURNAL_SETUP_INVALID"):
        MarketJournal(tmp_path / "runs", symbols=["SOXL"], deadline=context.closing, now=now,
                      code_files=sources(tmp_path), max_code_files=limit)
    assert not (tmp_path / "runs").exists()


def test_noise_too_many_sources_rejected_before_private_root_creation(tmp_path, context):
    with pytest.raises(noise.NoiseCaptureError, match="SOURCES_INVALID"):
        noise.make_noise_capture(root=tmp_path / "captures", context=context, source_paths=sources(tmp_path, 97),
                                 clock=lambda: context.opening + timedelta(minutes=15))
    assert not (tmp_path / "captures").exists()


def test_setup_failure_is_fixed_and_control_remains_for_diagnosis(tmp_path, context):
    with pytest.raises(noise.NoiseCaptureError, match="^PAPER_NOISE_CAPTURE_SETUP_FAILED$") as caught:
        noise.make_noise_capture(root=tmp_path / "captures", context=context,
            source_paths={"source.py": tmp_path / "PRIVATE_MISSING_FILE"},
            clock=lambda: context.opening + timedelta(minutes=15))
    assert "PRIVATE" not in str(caught.value)
    assert len(list((tmp_path / "captures").glob("capture-*/control.json"))) == 1


def test_thread_start_failure_closes_already_open_journal(monkeypatch, tmp_path, context):
    made = []
    real = noise.MarketJournal

    def factory(*args, **kwargs):
        journal = real(*args, **kwargs)
        made.append(journal)
        return journal

    def fail_start(_):
        raise RuntimeError("PRIVATE_THREAD_FAILURE")

    monkeypatch.setattr(noise, "MarketJournal", factory)
    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(noise.NoiseCaptureError, match="^PAPER_NOISE_CAPTURE_SETUP_FAILED$"):
        noise.make_noise_capture(root=tmp_path / "captures", context=context,
            source_paths=sources(tmp_path), clock=lambda: context.opening + timedelta(minutes=15), monotonic=lambda: 100.)
    assert len(made) == 1 and made[0]._events is None
    assert verify_completed_journal(made[0].path)["status"] == "FAILED"


def test_byte_cap_remains_limited_evidence_without_rotation(monkeypatch, tmp_path, context):
    real = noise.MarketJournal

    def tiny(*args, **kwargs):
        return real(*args, **kwargs, max_bytes=32768)

    monkeypatch.setattr(noise, "MarketJournal", tiny)
    now = context.opening + timedelta(minutes=15)
    capture = noise.make_noise_capture(root=tmp_path / "captures", context=context,
        source_paths=sources(tmp_path), clock=lambda: now, monotonic=lambda: 100.)
    try:
        for _ in range(500):
            capture.message({"topic": "trade:us:SOXL", "data": {
                "timestamp": now.isoformat(), "price": 42, "volume": 1}})
        final = capture.close()
        assert final["status"] == "LIMITED" and final["reason"] == "BYTE_LIMIT"
        assert final["callback_capture"]["discarded"] > 0
        checked = verify_completed_journal(final["path"])
        assert checked["status"] == "LIMITED" and checked["market_feed_complete"] is False
        assert len(list((tmp_path / "captures").glob("capture-*/journals/*"))) == 1
    finally:
        capture.close()


def test_monotonic_deadline_without_market_samples_is_not_feed_coverage(tmp_path, context):
    clock = Clock(context.opening + timedelta(minutes=15))
    capture = noise.make_noise_capture(root=tmp_path / "captures", context=context,
        source_paths=sources(tmp_path), clock=clock.wall, monotonic=clock.monotonic)
    clock.at = context.closing - timedelta(seconds=1)
    clock.mono += 22500
    final = settle(capture)
    path = Path(final["path"])
    seal = json.loads((path / "seal.json").read_bytes())
    checked = verify_completed_journal(path)
    assert final["status"] == "COMPLETE" and seal["deadline_basis"] == "MONOTONIC"
    assert checked["events"] == 0 and checked["market_feed_complete"] is False
    assert checked["execution_verified"] is False


def test_actual_noise_source_list_fits_explicit_capture_contract(monkeypatch, tmp_path, context):
    # Stage every actual profile source, with no draft or missing-file fallback.
    source_root = tmp_path / "source-snapshot"
    source_root.mkdir()
    names = noise.paper_profile.NOISE_SOURCE_FILES
    assert len(names) > 32
    for name in names:
        original = noise.paper_profile.ROOT / name
        assert original.is_file()
        target = source_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(original.read_bytes())
    monkeypatch.setattr(noise.paper_profile, "ROOT", source_root)
    capture = noise.make_noise_capture(root=tmp_path / "captures", context=context,
        clock=lambda: context.opening + timedelta(minutes=15), monotonic=lambda: 100.)
    final = capture.close(timeout=None)
    assert verify_completed_journal(final["path"])["verified"]
    protocol = json.loads((Path(final["path"]) / "protocol.json").read_bytes())
    assert len(protocol["code_files"]) == len(names)
    assert {row["path"] for row in protocol["code_files"]} == {"code/" + name for name in names}


def test_failed_setup_waits_for_owned_writer_cleanup(monkeypatch, tmp_path, context):
    waits = []

    class FailedCapture:
        def __init__(self, *_args, **_kwargs):
            pass

        def snapshot(self):
            return {"status": "FAILED", "reason": "IO_ERROR"}

        def close(self, *, timeout):
            waits.append(timeout)

    monkeypatch.setattr(noise, "MarketCapture", FailedCapture)
    with pytest.raises(noise.NoiseCaptureError, match="^PAPER_NOISE_CAPTURE_SETUP_FAILED$"):
        noise.make_noise_capture(root=tmp_path / "captures", context=context,
            source_paths=sources(tmp_path), clock=lambda: context.opening + timedelta(minutes=15))
    assert waits == [None]
