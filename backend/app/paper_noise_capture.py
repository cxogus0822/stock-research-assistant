"""Explicit SOXL Noise session capture of normalized callback arrivals.

This is bounded evidence collection, not a raw WebSocket byte recording or proof
of complete exchange coverage. It neither authorizes entries nor owns a broker.
The caller must verify the durable profile/input binding before opening capture.
"""
from __future__ import annotations

import os
import time
from datetime import timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

from backend.app import noise_evidence_archive as fs
from backend.app import paper_profile
from backend.app.market import NY
from backend.app.market_capture import MAX_EXPLICIT_DURATION_SECONDS, MarketCapture, utcnow
from backend.app.market_journal import MAX_EXPLICIT_CODE_FILES, MarketJournal, verify_completed_journal
from backend.app.paper_noise_context import NoiseAreaContext

VERSION = "noise-market-capture-v1"


class NoiseCaptureError(ValueError):
    """Fixed diagnostic errors without paths, responses or credentials."""


def make_noise_capture(*, root, context, source_paths=None, clock=utcnow, monotonic=time.monotonic):
    """Open a private, exclusive per-run control and capture until session close.

    Generic controls remain capped at five hours. Only this explicit opener
    opts into a 6h30m upper bound and up to96 source snapshots. A normal session
    opened at +15min therefore has6h15m remaining; early closes use the calendar.
    A failed setup never returns a successful recorder. Captures do not rotate;
    the existing128MiB limit remains an explicit incomplete-evidence outcome.
    """
    capture = None
    try:
        if type(context) is not NoiseAreaContext or context.schema_version != 2 or context.symbol != "SOXL":
            raise NoiseCaptureError("PAPER_NOISE_CAPTURE_CONTEXT_INVALID")
        path = Path(root)
        if not path.is_absolute() or ".." in path.parts:
            raise NoiseCaptureError("PAPER_NOISE_CAPTURE_ROOT_INVALID")
        now = fs._time(clock())
        # Revalidate the supplied immutable snapshot against availability now.
        # Archive authenticity/current action entry permission belongs to caller.
        context = NoiseAreaContext(context.as_dict(), as_of=now)
        start = context.opening + timedelta(minutes=15)
        if (context.day != now.astimezone(NY).date().isoformat()
                or not start <= now < context.closing
                or (context.closing - now).total_seconds() > MAX_EXPLICIT_DURATION_SECONDS):
            raise NoiseCaptureError("PAPER_NOISE_CAPTURE_WINDOW_INVALID")
        sources = paper_profile._sources(source_paths, schema_version=2)
        if not 1 <= len(sources) <= MAX_EXPLICIT_CODE_FILES:
            raise NoiseCaptureError("PAPER_NOISE_CAPTURE_SOURCES_INVALID")
        name = "capture-" + uuid4().hex
        control = dict(version=1, enabled=True, not_before=now.isoformat(),
                       deadline=context.closing.isoformat())
        scope = dict(version=VERSION, context_sha256=context.sha256, day=context.day, symbol="SOXL",
                     planned_start=start.isoformat(), requested_start=now.isoformat(),
                     deadline=context.closing.isoformat(), capture_kind="NORMALIZED_CALLBACK_ARRIVALS",
                     market_feed_complete=False, execution_verified=False)
        with fs._directory(path, create=True) as parent:
            os.mkdir(name, 0o700, dir_fd=parent)
            with fs._subdirectory(parent, name) as directory:
                fs._write(directory, "control.json", fs._json(control))
                fs._write(directory, "scope.json", fs._json(scope))
                os.mkdir("journals", 0o700, dir_fd=directory)
                os.fsync(directory)
            os.fsync(parent)
        capture = MarketCapture(path / name / "control.json", path / name / "journals",
            symbols=("SOXL",), code_files=sources, clock=clock, monotonic=monotonic,
            max_duration_seconds=MAX_EXPLICIT_DURATION_SECONDS,
            factory=partial(MarketJournal, max_code_files=MAX_EXPLICIT_CODE_FILES))
        if capture.snapshot().get("status") != "RUNNING":
            raise NoiseCaptureError("PAPER_NOISE_CAPTURE_SETUP_FAILED")
        return capture
    except Exception as error:
        if capture is not None:
            try:
                capture.close(timeout=None)
            except Exception:
                pass
        if isinstance(error, NoiseCaptureError):
            raise
        raise NoiseCaptureError("PAPER_NOISE_CAPTURE_SETUP_FAILED") from None


def finish_capture_evidence(capture):
    """Synchronously verify an already drained artifact; never close or mutate it.

    The caller runs this off the event loop after close(timeout=None). A valid
    seal verifies this artifact only. Even a normal deadline with samples never
    establishes complete market/session coverage or successful PAPER execution.
    """
    result = dict(capture_kind="NORMALIZED_CALLBACK_ARRIVALS", status="UNAVAILABLE",
        artifact_verified=False, verification=None, reason="CAPTURE_UNAVAILABLE",
        reasons=["CAPTURE_UNAVAILABLE"], messages=None, rejected=None, discarded=None,
        evidence_incomplete=True, market_feed_complete=False, execution_verified=False)
    if capture is None:
        return result
    try:
        snapshot = capture.snapshot()
    except Exception:
        result.update(reason="CAPTURE_SNAPSHOT_FAILED", reasons=["CAPTURE_SNAPSHOT_FAILED"])
        return result
    if type(snapshot) is not dict:
        result.update(reason="CAPTURE_SNAPSHOT_INVALID", reasons=["CAPTURE_SNAPSHOT_INVALID"])
        return result
    status = snapshot.get("status")
    if type(status) is not str or status not in {"DISABLED", "RUNNING", "FAILED", "LIMITED", "STOPPED", "COMPLETE"}:
        result.update(reason="CAPTURE_SNAPSHOT_INVALID", reasons=["CAPTURE_SNAPSHOT_INVALID"])
        return result
    result["status"] = status
    reasons = []
    if status != "COMPLETE":
        reasons.append({"DISABLED": "CAPTURE_UNAVAILABLE", "RUNNING": "CAPTURE_NOT_FINISHED",
                        "FAILED": "CAPTURE_FAILED", "LIMITED": "CAPTURE_LIMITED",
                        "STOPPED": "CAPTURE_STOPPED_PARTIAL"}[status])
    counters = snapshot.get("callback_capture")
    if (type(counters) is not dict or set(counters) != {"enqueued", "discarded", "ignored"}
            or any(type(value) is not int or value < 0 for value in counters.values())):
        reasons.append("CAPTURE_CALLBACK_COUNTS_INVALID")
    else:
        result["discarded"] = counters["discarded"]
        if counters["discarded"]:
            reasons.append("CAPTURE_ARRIVALS_DISCARDED")
    path = snapshot.get("path")
    verified = None
    if type(path) is str and path:
        try:
            verified = verify_completed_journal(path)
        except Exception:
            pass
    if verified is None:
        reasons.append("CAPTURE_ARTIFACT_UNVERIFIED")
    elif (snapshot.get("sealed") is not True or any(
            type(snapshot.get(key)) is not type(verified[key]) or snapshot.get(key) != verified[key]
            for key in ("status", "reason", "events", "messages", "rejected", "bytes"))):
        # A valid unrelated/older seal cannot validate this current snapshot.
        reasons.append("CAPTURE_ARTIFACT_SNAPSHOT_MISMATCH")
        verified = None
    else:
        result.update(artifact_verified=True, verification=verified)
    for key in ("messages", "rejected"):
        value = verified[key] if verified is not None else snapshot.get(key)
        if type(value) is int and value >= 0:
            result[key] = value
        else:
            reasons.append("CAPTURE_SAMPLE_COUNTS_UNKNOWN")
    if result["messages"] == 0:
        reasons.append("CAPTURE_NO_MARKET_SAMPLES")
    if result["rejected"]:
        reasons.append("CAPTURE_MARKET_FRAMES_REJECTED")
    reasons = list(dict.fromkeys(reasons))
    if reasons:
        result.update(reason=reasons[0], reasons=reasons)
    else:
        result.update(reason="CAPTURE_DEADLINE_COVERAGE_UNPROVEN",
                      reasons=["CAPTURE_DEADLINE_COVERAGE_UNPROVEN"], evidence_incomplete=None)
    return result
