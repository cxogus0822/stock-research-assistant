"""Optional market-only capture, isolated from the trading event loop.

One writer owns the journal. Callbacks enqueue bounded, owned projections without
disk I/O; a capture failure never becomes a broker reconnect or trading failure.
Callback timestamps follow WebSocket JSON decoding, not network packet arrival.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_MAX_DURATION_SECONDS = 5 * 3600
MAX_EXPLICIT_DURATION_SECONDS = 6 * 3600 + 30 * 60


def utcnow():
    return datetime.now(timezone.utc)


def _utc(value):
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if at.tzinfo is None:
        raise ValueError("TIMEZONE_REQUIRED")
    return at.astimezone(timezone.utc)


class MarketCapture:
    def __init__(
        self,
        control,
        root,
        *,
        symbols,
        code_files,
        clock=utcnow,
        monotonic=time.monotonic,
        queue_limit=2000,
        factory=None,
        sanitizer=None,
        max_duration_seconds=DEFAULT_MAX_DURATION_SECONDS,
    ):
        self.clock = clock
        self.monotonic = monotonic
        self.symbols = tuple(symbols)
        if type(queue_limit) is not int or not 1 <= queue_limit <= 10000:
            raise ValueError("CAPTURE_QUEUE_LIMIT_INVALID")
        if (type(max_duration_seconds) is not int
                or not 1 <= max_duration_seconds <= MAX_EXPLICIT_DURATION_SECONDS):
            raise ValueError("CAPTURE_DURATION_LIMIT_INVALID")
        self._lock = threading.Lock()
        self._queue = queue.Queue(maxsize=queue_limit)
        self._stop = threading.Event()
        self._thread = None
        self._journal = None
        self._reason = None
        self._accepting = False
        self._stats = dict(enqueued=0, discarded=0, ignored=0)
        self._snapshot = dict(status="DISABLED", reason="NOT_CONFIGURED")
        try:
            path = Path(control)
            if not path.exists():
                return
            if path.stat().st_size > 2048:
                raise ValueError("CONTROL_TOO_LARGE")
            options = json.loads(path.read_bytes())
            if set(options) != {"version", "enabled", "not_before", "deadline"}:
                raise ValueError("CONTROL_KEYS_INVALID")
            if type(options["version"]) is not int or options["version"] != 1:
                raise ValueError("CONTROL_VERSION_INVALID")
            if type(options["enabled"]) is not bool:
                raise ValueError("CONTROL_ENABLED_INVALID")
            if not options["enabled"]:
                return
            start, self.deadline = _utc(options["not_before"]), _utc(options["deadline"])
            now = clock()
            if not timedelta(0) < self.deadline - start <= timedelta(seconds=max_duration_seconds):
                raise ValueError("CONTROL_DURATION_INVALID")
            if now < start or now >= self.deadline:
                self._snapshot = dict(status="DISABLED", reason="OUTSIDE_CAPTURE_WINDOW")
                return
            monotonic_start = monotonic()
            self._monotonic_deadline = monotonic_start + (self.deadline - now).total_seconds()
            if factory is None or sanitizer is None:
                from backend.app.market_journal import MarketJournal, sanitize_message

                factory = factory or MarketJournal
                sanitizer = sanitizer or sanitize_message
            self._sanitize = sanitizer
            # Setup completes before stream producer tasks start.
            self._journal = factory(
                root,
                symbols=self.symbols,
                deadline=self.deadline,
                now=now,
                code_files=code_files,
                monotonic_start=monotonic_start,
            )
            self._snapshot = self._journal.snapshot()
            self._accepting = True
            self._thread = threading.Thread(target=self._write_loop, name="market-journal", daemon=True)
            self._thread.start()
        except Exception:
            self._accepting = False
            self._thread = None
            # Thread startup can fail after the journal opened its event file.
            # No writer is running in this setup path; close its owned resources.
            if self._journal is not None:
                try:
                    self._journal.finish("IO_ERROR", clock(), monotonic_seconds=monotonic())
                except Exception:
                    pass
            self._snapshot = dict(status="FAILED", reason="CAPTURE_SETUP_FAILED")

    def snapshot(self):
        with self._lock:
            return {**self._snapshot, "callback_capture": dict(self._stats)}

    def _stop_with(self, reason):
        with self._lock:
            self._accepting = False
            if self._reason is None or reason in {"IO_ERROR", "BACKPRESSURE"}:
                self._reason = reason
        self._stop.set()

    def _enqueue(self, kind, payload, at, monotonic_at):
        with self._lock:
            if not self._accepting:
                return
            if at >= self.deadline or monotonic_at >= self._monotonic_deadline:
                self._accepting = False
                self._reason = "DEADLINE"
                self._stop.set()
                return
            try:
                self._queue.put_nowait((kind, payload, at, monotonic_at))
                self._stats["enqueued"] += 1
            except queue.Full:
                self._stats["discarded"] += 1
                self._accepting = False
                self._reason = "BACKPRESSURE"
                self._stop.set()

    def message(self, msg):
        if not self._accepting:
            return
        try:
            at, monotonic_at = self.clock(), self.monotonic()
            payload = self._sanitize(msg, self.symbols)
            if payload is None:
                with self._lock:
                    self._stats["ignored"] += 1
                return
            self._enqueue("message", payload, at, monotonic_at)
        except Exception:
            self._stop_with("IO_ERROR")

    def status(self, value):
        if not self._accepting:
            return
        try:
            at, monotonic_at = self.clock(), self.monotonic()
            safe = value if value in {"CONNECTED", "DISCONNECTED", "RECONNECTING"} else "INVALID_STATUS"
            self._enqueue("status", safe, at, monotonic_at)
        except Exception:
            self._stop_with("IO_ERROR")

    def _write_loop(self):
        reason = "IO_ERROR"
        try:
            while True:
                now = self.clock()
                expired = now >= self.deadline or self.monotonic() >= self._monotonic_deadline
                if expired:
                    with self._lock:
                        self._accepting = False
                        self._reason = self._reason or "DEADLINE"
                    self._stop.set()
                if self._stop.is_set():
                    reason = self._reason or "ENGINE_STOPPED"
                    # Preserve arrivals already accepted inside the time window;
                    # their original clocks, not writer wake time, are recorded.
                    if reason not in {"ENGINE_STOPPED", "DEADLINE"} or self._queue.empty():
                        break
                try:
                    kind, payload, at, monotonic_at = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                try:
                    if kind == "message":
                        written = self._journal.record_message(payload, at, monotonic_at)
                    else:
                        written = self._journal.record_status(payload, at, monotonic_at)
                except Exception:
                    with self._lock:
                        self._stats["discarded"] += 1
                    raise
                snapshot = self._journal.snapshot()
                with self._lock:
                    self._snapshot = snapshot
                    if not written:
                        self._stats["discarded"] += 1
                if snapshot.get("status") != "RUNNING":
                    return
        except Exception:
            reason = "IO_ERROR"
        finally:
            with self._lock:
                self._accepting = False
                self._stats["discarded"] += self._queue.qsize()
            try:
                snapshot = self._journal.finish(reason, self.clock(), monotonic_seconds=self.monotonic())
            except Exception:
                snapshot = {**self._snapshot, "status": "FAILED", "reason": "CAPTURE_FINALIZE_FAILED"}
            with self._lock:
                self._snapshot = snapshot

    def close(self, timeout=3):
        self._stop_with("ENGINE_STOPPED")
        if self._thread:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                with self._lock:
                    self._snapshot = {**self._snapshot, "status": "FAILED", "reason": "CAPTURE_STOP_TIMEOUT"}
        return self.snapshot()


def open_market_capture(project_root, symbols):
    root = Path(project_root)
    files = (
        "backend/app/market_capture.py",
        "backend/app/market_journal.py",
        "backend/app/engine.py",
        "backend/app/toss.py",
        "backend/app/microstructure.py",
        "backend/app/price_validation.py",
        "requirements-lock.txt",
    )
    return MarketCapture(
        root / "data/market-journal/control.json",
        root / "data/market-journal/runs",
        symbols=symbols,
        code_files={name: root / name for name in files},
    )
