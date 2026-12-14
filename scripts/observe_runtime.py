"""Collect local, read-only runtime health until an explicit UTC deadline."""

import argparse
import hashlib
import json
import os
import signal
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from backend.app.runtime_observation import (
    SUMMARY_SCHEMA_VERSION,
    canonical,
    envelope,
    failed_sample,
    final_seal,
    sample_state,
    summarize,
    utc,
    verify_completed_run,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ROOT = PROJECT_ROOT / "data/runtime-observation"
URL = "http://127.0.0.1:8000/api/state"


def write_new_bytes(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())


def write_new(path, value):
    write_new_bytes(path, (canonical(value) + "\n").encode("utf-8"))


def atomic_json(path, value):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as f:
        f.write(canonical(value) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def now():
    return datetime.now(timezone.utc)


def read_sample(timeout=4):
    try:
        with urlopen(URL, timeout=timeout) as response:
            state = json.load(response)
        return sample_state(state, now())
    except HTTPError:
        return failed_sample(now(), "API_HTTP_ERROR")
    except (URLError, OSError, TimeoutError):
        return failed_sample(now(), "API_UNAVAILABLE")
    except (ValueError, TypeError, KeyError, OverflowError):
        return failed_sample(now(), "API_INVALID_RESPONSE")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--until", required=True, help="Timezone-aware, explicit end timestamp")
    parser.add_argument("--interval", type=float, default=5)
    args = parser.parse_args()
    end = utc(args.until)
    started = now()
    started_monotonic = time.monotonic()
    if not end or not 0 < (end - started).total_seconds() <= 12 * 3600:
        raise ValueError("DEADLINE_MUST_BE_WITHIN_TWELVE_HOURS")
    if not 2 <= args.interval <= 60:
        raise ValueError("INVALID_POLL_INTERVAL")
    # One observer process only; it never owns or requests a Toss token.
    lock = socket.socket()
    stopped_signal = None
    previous_handlers = {}

    def request_stop(signum, _frame):
        nonlocal stopped_signal
        if stopped_signal is None:
            stopped_signal = f"SIGNAL_{signal.Signals(signum).name}"

    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        lock.bind(("127.0.0.1", 18975))
        run = ROOT / started.strftime("%Y%m%dT%H%M%S%fZ")
        run.mkdir(parents=True, exist_ok=False)
        source_bytes = {
            p: (PROJECT_ROOT / p).read_bytes()
            for p in (Path("scripts/observe_runtime.py"), Path("backend/app/runtime_observation.py"))
        }
        for path, raw in source_bytes.items():
            write_new_bytes(run / "code" / path, raw)
        write_new(
            run / "protocol.json",
            {
                "schema_version": 3,
                "summary_schema_version": SUMMARY_SCHEMA_VERSION,
                "started_at": started.isoformat(),
                "deadline": end.isoformat(),
                "interval_seconds": args.interval,
                "source": URL,
                "symbols": ["SOXL", "TQQQ"],
                "read_only": True,
                "label": "로컬 상태 관찰 · 실시간 주문 장부와 별도",
                "integrity": "해시 연결과 최종 검증값은 우발적인 변경·누락 확인용이며 변조 불가능성을 보장하지 않음",
                "source_provenance": "시작 시 참조 코드 원본 보존 · 실행 바이트코드의 독립 증명 아님",
                "code_sha256": {p.as_posix(): hashlib.sha256(raw).hexdigest() for p, raw in source_bytes.items()},
            },
        )
        samples, previous = [], None
        discarded_late = 0
        next_poll = time.monotonic()
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.signal(signum, request_stop)
        # Windows QPC includes standby/hibernate. Keep both UTC and monotonic
        # bounds; a backward wall-clock correction cannot extend this budget.
        deadline = started_monotonic + (end - started).total_seconds()
        with (run / "samples.jsonl").open("x", encoding="utf-8") as f:
            while (now() < end and time.monotonic() < deadline
                   and stopped_signal is None and not (run / "stop.request").exists()):
                remaining = min((end - now()).total_seconds(), deadline - time.monotonic())
                if remaining <= 0:
                    break
                sample = read_sample(timeout=min(4, remaining))
                observed_monotonic = time.monotonic()
                received_at = utc(sample.get("received_at"))
                if received_at is None:
                    raise ValueError("INVALID_OBSERVATION_TIME")
                if received_at >= end or now() >= end or observed_monotonic >= deadline:
                    discarded_late += 1
                    break
                sample["elapsed_monotonic_seconds"] = observed_monotonic - started_monotonic
                row = envelope(sample, len(samples) + 1, previous)
                f.write(canonical(row) + "\n")
                f.flush()
                os.fsync(f.fileno())
                previous = row["sha256"]
                samples.append(sample)
                summary = {
                    **summarize(samples, args.interval),
                    "status": "RUNNING",
                    "deadline": end.isoformat(),
                    "run": run.name,
                    "discarded_late_samples": discarded_late,
                }
                atomic_json(run / "latest.json", summary)
                atomic_json(ROOT / "latest.json", summary)
                next_poll += args.interval
                monotonic_now = time.monotonic()
                if next_poll <= monotonic_now:
                    # Missed samples stay missing. Never manufacture a burst of
                    # post-resume samples to catch up with the old schedule.
                    next_poll = monotonic_now + args.interval
                wait_end = time.monotonic() + max(
                        0,
                        min(
                            next_poll - monotonic_now,
                            deadline - monotonic_now,
                            (end - now()).total_seconds(),
                            args.interval,
                        ),
                )
                # No locking primitives in the signal handler. Short bounded
                # sleeps let SIGINT/SIGTERM stop promptly without lock reentry.
                while (stopped_signal is None and time.monotonic() < wait_end
                       and not (run / "stop.request").exists()):
                    time.sleep(min(0.25, max(0, wait_end - time.monotonic())))
        requested_stop = (run / "stop.request").exists()
        summary = {
            **summarize(samples, args.interval),
            "status": "STOPPED" if requested_stop or stopped_signal else "COMPLETED",
            "completion_reason": stopped_signal or (
                "STOP_REQUEST" if requested_stop else ("UTC_DEADLINE" if now() >= end else "MONOTONIC_BUDGET")
            ),
            "run": run.name,
            "finished_at": now().isoformat(),
            "deadline": end.isoformat(),
            "discarded_late_samples": discarded_late,
        }
        write_new(run / "result.json", summary)
        write_new(
            run / "seal.json",
            final_seal(
                (run / "protocol.json").read_bytes(),
                len(samples),
                previous,
                (run / "result.json").read_bytes(),
            ),
        )
        verify_completed_run(run)
        atomic_json(run / "latest.json", summary)
        atomic_json(ROOT / "latest.json", summary)
        print(canonical(summary))
    finally:
        for signum, previous_handler in previous_handlers.items():
            signal.signal(signum, previous_handler)
        lock.close()


if __name__ == "__main__":
    main()
