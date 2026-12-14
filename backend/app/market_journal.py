"""Opt-in normalized market-arrival journal, not a complete feed or fill ledger.

Mutating methods perform synchronous bounded disk I/O and belong on one writer
thread, never the trading callback. ``monotonic_seconds`` is absolute process
monotonic time (time.monotonic), not exchange time or elapsed-from-run time.
Files are append-only through this API; hash verification detects inconsistency,
not authenticity against an attacker able to replace every file and digest.
A failed clock or disk may prevent sealing; unsealed files never verify as a
completed run. Finishing a clock failure requires a non-regressing final clock.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

VERSION = 1
ALLOWED_SYMBOLS = frozenset({"SOXL", "TQQQ", "QQQ", "SMH", "NVDA", "AMD", "AVGO"})
STATUSES = frozenset({"CONNECTED", "DISCONNECTED", "RECONNECTING"})
REJECTIONS = frozenset({
    "INVALID_FRAME", "INVALID_TRADE", "INVALID_ORDERBOOK", "INVALID_STATUS", "DEPTH_LIMIT",
    "FUTURE_EXCHANGE_TIME",
})
FINISH_STATUS = {"DEADLINE": "COMPLETE", "ENGINE_STOPPED": "STOPPED", "USER_STOP": "STOPPED",
                 "BACKPRESSURE": "FAILED", "IO_ERROR": "FAILED", "CLOCK_ERROR": "FAILED",
                 "BYTE_LIMIT": "LIMITED", "UNRECOGNIZED_STOP": "STOPPED"}
MAX_DEPTH = 10
MAX_ROW_BYTES = 16384
SEAL_RESERVE = 16384
MAX_CODE_BYTES = 1024 * 1024
MAX_METADATA_BYTES = 32768
DEFAULT_MAX_CODE_FILES = 32
MAX_EXPLICIT_CODE_FILES = 96


class JournalError(RuntimeError):
    """Fixed, credential-free error codes only."""


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("utf-8")


def _hash(value):
    return hashlib.sha256(value).hexdigest()


def _utc(value):
    if isinstance(value, str):
        if len(value) > 64:
            raise ValueError
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError
    return value.astimezone(timezone.utc)


def _number(value, *, positive=False):
    if type(value) not in (str, int, float) or isinstance(value, str) and len(value) > 32:
        raise ValueError
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 1e12 or positive and number <= 0:
        raise ValueError
    return number


def _symbols(symbols):
    if type(symbols) not in (tuple, list, set, frozenset) or not symbols or len(symbols) > len(ALLOWED_SYMBOLS):
        raise JournalError("JOURNAL_SYMBOLS_INVALID")
    if any(type(s) is not str or s not in ALLOWED_SYMBOLS for s in symbols):
        raise JournalError("JOURNAL_SYMBOLS_INVALID")
    return tuple(dict.fromkeys(symbols))


def sanitize_message(msg, symbols):
    """Owned whitelist projection; never retain unknown fields or raw topics.

    None means ignored nonmarket/personal traffic. A fixed rejection projection
    preserves the existence of a malformed market frame without its raw data.
    Exact duplicate market frames remain separate arrivals intentionally.
    """
    symbols = _symbols(symbols)
    if type(msg) is not dict:
        return {"journal_rejection": "INVALID_FRAME"}
    if set(msg) == {"journal_rejection"}:
        rejection = msg["journal_rejection"]
        return {"journal_rejection": rejection if type(rejection) is str and rejection in REJECTIONS else "INVALID_FRAME"}
    topic = msg.get("topic")
    allowed = {f"{kind}:us:{symbol}" for kind in ("trade", "orderbook") for symbol in symbols}
    if type(topic) is not str or topic not in allowed:
        return None
    kind = topic.split(":", 1)[0]
    data = msg.get("data")
    try:
        if type(data) is not dict:
            raise ValueError
        at = _utc(data["timestamp"]).isoformat()
        if kind == "trade":
            safe = {"timestamp": at, "price": _number(data["price"], positive=True),
                    "volume": _number(data["volume"])}
        else:
            safe = {"timestamp": at}
            for side in ("bids", "asks"):
                levels = data[side]
                if type(levels) is not list or not levels:
                    raise ValueError
                if len(levels) > MAX_DEPTH:
                    return {"journal_rejection": "DEPTH_LIMIT"}
                safe[side] = []
                for level in levels:
                    if type(level) is not dict:
                        raise ValueError
                    safe[side].append({"price": _number(level["price"], positive=True),
                                       "volume": _number(level["volume"])})
            if max(x["price"] for x in safe["bids"]) >= min(x["price"] for x in safe["asks"]):
                raise ValueError
        return {"topic": topic, "data": safe}
    except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
        return {"journal_rejection": "INVALID_TRADE" if kind == "trade" else "INVALID_ORDERBOOK"}


def _code_name(name):
    if type(name) is not str or len(name) > 160 or "\\" in name or ":" in name:
        raise ValueError
    path = PurePosixPath(name)
    if path.is_absolute() or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", p) for p in path.parts):
        raise ValueError
    if path.suffix not in {".py", ".toml"} and path.name != "requirements-lock.txt":
        raise ValueError
    return path.as_posix()


def _exclusive(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        if stream.write(raw) != len(raw):
            raise OSError
        stream.flush()
        os.fsync(stream.fileno())


def _bounded_read(path, limit):
    if path.stat().st_size > limit:
        raise ValueError
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError
    return raw


class MarketJournal:
    def __init__(self, root, *, symbols, deadline, now, code_files, max_bytes=128 * 1024 * 1024,
                 monotonic_start=None, max_code_files=DEFAULT_MAX_CODE_FILES):
        self.symbols = _symbols(symbols)
        try:
            self.started, self.deadline = _utc(now), _utc(deadline)
            duration = (self.deadline - self.started).total_seconds()
            mono = time.monotonic() if monotonic_start is None else monotonic_start
            mono = _number(mono)
            if not 0 < duration <= 24 * 3600 or type(max_bytes) is not int or not 32768 <= max_bytes <= 128 * 1024 * 1024:
                raise ValueError
            if (type(max_code_files) is not int
                    or not 1 <= max_code_files <= MAX_EXPLICIT_CODE_FILES
                    or type(code_files) is not dict or not 1 <= len(code_files) <= max_code_files):
                raise ValueError
            copies, names = [], set()
            for name, source in code_files.items():
                name = _code_name(name)
                source = Path(source)
                if name in names or source.is_symlink():
                    raise ValueError
                names.add(name)
                if source.suffix not in {".py", ".toml"} and source.name != "requirements-lock.txt":
                    raise ValueError
                raw = _bounded_read(source, MAX_CODE_BYTES)
                copies.append((name, raw))
        except JournalError:
            raise
        except (ValueError, TypeError, OSError, AttributeError, OverflowError):
            raise JournalError("JOURNAL_SETUP_INVALID") from None
        self.path = Path(root) / (self.started.strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:12])
        self.protocol = {
            "version": VERSION, "started_at": self.started.isoformat(), "deadline": self.deadline.isoformat(),
            "monotonic_start": mono, "duration_seconds": duration, "symbols": list(self.symbols),
            "max_bytes": max_bytes, "max_row_bytes": MAX_ROW_BYTES, "max_depth": MAX_DEPTH,
            "capture_kind": "NORMALIZED_CALLBACK_ARRIVALS", "market_feed_complete": False,
            "execution_verified": False,
            "code_files": [{"path": "code/" + name, "bytes": len(raw), "sha256": _hash(raw)} for name, raw in copies],
        }
        protocol_raw = _encoded(self.protocol) + b"\n"
        setup_bytes = len(protocol_raw) + sum(len(raw) for _, raw in copies)
        if len(protocol_raw) > MAX_METADATA_BYTES or setup_bytes + SEAL_RESERVE > max_bytes:
            raise JournalError("JOURNAL_SETUP_TOO_LARGE")
        self._status, self._reason, self._sealed = "RUNNING", None, False
        self._count = self._messages = self._statuses = self._rejected = self._ignored = 0
        self._bytes, self._max_bytes = setup_bytes, max_bytes
        self._protocol_hash = self._last_hash = _hash(protocol_raw)
        self._last_received, self._last_mono = self.started, mono
        self._mono_deadline = mono + duration
        self._events = None
        try:
            self.path.mkdir(parents=True, exist_ok=False)
            for name, raw in copies:
                _exclusive(self.path / "code" / name, raw)
            _exclusive(self.path / "protocol.json", protocol_raw)
            self._events = (self.path / "events.jsonl").open("xb", buffering=0)
        except OSError:
            self._failed("IO_ERROR")
            raise JournalError("JOURNAL_IO_ERROR") from None
        self._publish()

    def _publish(self):
        self._summary = {
            "status": self._status, "reason": self._reason, "path": str(self.path), "sealed": self._sealed,
            "started_at": self.started.isoformat(), "deadline": self.deadline.isoformat(),
            "events": self._count, "messages": self._messages, "statuses": self._statuses,
            "rejected": self._rejected, "ignored": self._ignored, "bytes": self._bytes,
            "last_received_at": self._last_received.isoformat() if self._count else None,
            "max_bytes": self._max_bytes, "market_feed_complete": False, "execution_verified": False,
        }

    def snapshot(self):
        # An atomically replaced flat cache avoids waiting on writer disk I/O.
        return dict(self._summary)

    def _failed(self, reason):
        if self._status != "FAILED":
            self._status, self._reason = "FAILED", reason
        if self._events is not None:
            try:
                self._events.close()
            except OSError:
                pass
            self._events = None
        self._publish()

    def _clock(self, at, mono):
        try:
            at, mono = _utc(at), _number(mono)
            if at < self._last_received or mono < self._last_mono:
                raise ValueError
            return at, mono
        except (ValueError, TypeError, AttributeError, OverflowError):
            self._failed("CLOCK_ERROR")
            raise JournalError("JOURNAL_CLOCK_INVALID") from None

    def tick(self, now, monotonic_seconds):
        if self._status != "RUNNING":
            return False
        now, mono = self._clock(now, monotonic_seconds)
        if now >= self.deadline or mono >= self._mono_deadline:
            self.finish("DEADLINE", now, monotonic_seconds=mono)
            return False
        return True

    def _append(self, payload, received_at, monotonic_seconds):
        if not self.tick(received_at, monotonic_seconds):
            return False
        at, mono = _utc(received_at), float(monotonic_seconds)
        row = {"seq": self._count + 1, "received_at": at.isoformat(), "monotonic_seconds": mono,
               "prev_hash": self._last_hash, **payload}
        row["hash"] = _hash(_encoded(row))
        raw = _encoded(row) + b"\n"
        if len(raw) > MAX_ROW_BYTES or self._bytes + len(raw) + SEAL_RESERVE > self._max_bytes:
            self.finish("BYTE_LIMIT", at, monotonic_seconds=mono)
            return False
        try:
            if self._events.write(raw) != len(raw):
                raise OSError
        except (OSError, ValueError):
            self._failed("IO_ERROR")
            raise JournalError("JOURNAL_IO_ERROR") from None
        self._bytes += len(raw)
        self._count += 1
        self._last_received, self._last_mono, self._last_hash = at, mono, row["hash"]
        self._messages += row["kind"] == "message"
        self._statuses += row["kind"] == "status"
        self._rejected += row["kind"] == "rejected"
        self._publish()
        return True

    def record_message(self, msg, received_at, monotonic_seconds):
        if not self.tick(received_at, monotonic_seconds):
            return False
        safe = sanitize_message(msg, self.symbols)
        if safe is None:
            self._ignored += 1
            self._publish()
            return False
        if "journal_rejection" in safe:
            payload = {"kind": "rejected", "code": safe["journal_rejection"]}
        elif _utc(safe["data"]["timestamp"]) > _utc(received_at):
            payload = {"kind": "rejected", "code": "FUTURE_EXCHANGE_TIME"}
        else:
            payload = {"kind": "message", "message": safe}
        return self._append(payload, received_at, monotonic_seconds)

    def record_status(self, status, received_at, monotonic_seconds):
        payload = ({"kind": "status", "status": status} if type(status) is str and status in STATUSES
                   else {"kind": "rejected", "code": "INVALID_STATUS"})
        return self._append(payload, received_at, monotonic_seconds)

    def finish(self, reason, now, monotonic_seconds=None):
        if self._sealed:
            return self.snapshot()
        mono = time.monotonic() if monotonic_seconds is None else monotonic_seconds
        now, mono = self._clock(now, mono)
        if self._status == "FAILED":
            reason = self._reason
        if type(reason) is not str or reason not in FINISH_STATUS:
            reason = "UNRECOGNIZED_STOP"
        if reason == "DEADLINE" and now < self.deadline and mono < self._mono_deadline:
            raise JournalError("JOURNAL_DEADLINE_NOT_REACHED")
        seal = {
            "version": VERSION, "status": FINISH_STATUS[reason], "reason": reason,
            "protocol_sha256": self._protocol_hash, "events": self._count, "last_hash": self._last_hash,
            "messages": self._messages, "statuses": self._statuses, "rejected": self._rejected,
            "ignored": self._ignored, "finished_at": now.isoformat(), "monotonic_finished": mono,
            "deadline_basis": "UTC" if now >= self.deadline else "MONOTONIC" if mono >= self._mono_deadline else None,
            "market_feed_complete": False, "execution_verified": False, "total_bytes": 0,
        }
        try:
            if self._events is not None:
                self._events.flush()
                os.fsync(self._events.fileno())
                self._events.close()
                self._events = None
            actual_bytes = sum(path.stat().st_size for path in self.path.rglob("*") if path.is_file())
            for _ in range(5):
                seal["seal_sha256"] = _hash(_encoded({k: v for k, v in seal.items() if k != "seal_sha256"}))
                raw = _encoded(seal) + b"\n"
                total = actual_bytes + len(raw)
                if seal["total_bytes"] == total:
                    break
                seal["total_bytes"] = total
            if seal["total_bytes"] != total or total > self._max_bytes or len(raw) > SEAL_RESERVE:
                raise OSError
            _exclusive(self.path / "seal.json", raw)
        except (OSError, ValueError):
            self._failed("IO_ERROR")
            raise JournalError("JOURNAL_IO_ERROR") from None
        self._status, self._reason, self._sealed, self._bytes = seal["status"], reason, True, total
        self._publish()
        return self.snapshot()


def verify_completed_journal(path):
    """Verify a sealed run; STOPPED/LIMITED/FAILED remain explicitly partial.

    The returned verified flag concerns this recorded artifact only. It does not
    assert complete exchange coverage, correct strategy decisions, or any fills.
    """
    root = Path(path)
    try:
        if root.is_symlink():
            raise ValueError
        # Reject linked directories before following any artifact path, and size
        # metadata before reading it so a corrupt archive cannot allocate freely.
        paths = list(root.rglob("*"))
        if any(p.is_symlink() for p in paths):
            raise ValueError
        for name, limit in (("protocol.json", MAX_METADATA_BYTES), ("seal.json", SEAL_RESERVE)):
            if (root / name).stat().st_size > limit:
                raise ValueError
        protocol_raw = _bounded_read(root / "protocol.json", MAX_METADATA_BYTES)
        seal_raw = _bounded_read(root / "seal.json", SEAL_RESERVE)
        if len(protocol_raw) > MAX_METADATA_BYTES or len(seal_raw) > SEAL_RESERVE:
            raise ValueError
        protocol, seal = json.loads(protocol_raw), json.loads(seal_raw)
        protocol_keys = {"version", "started_at", "deadline", "monotonic_start", "duration_seconds",
                         "symbols", "max_bytes", "max_row_bytes", "max_depth", "capture_kind",
                         "market_feed_complete", "execution_verified", "code_files"}
        seal_keys = {"version", "status", "reason", "protocol_sha256", "events", "last_hash",
                     "messages", "statuses", "rejected", "ignored", "finished_at", "monotonic_finished",
                     "deadline_basis", "market_feed_complete", "execution_verified", "total_bytes", "seal_sha256"}
        if type(protocol) is not dict or type(seal) is not dict or set(protocol) != protocol_keys or set(seal) != seal_keys:
            raise ValueError
        if any(p["market_feed_complete"] is not False or p["execution_verified"] is not False for p in (protocol, seal)):
            raise ValueError
        if any(type(p["version"]) is not int or p["version"] != VERSION for p in (protocol, seal)):
            raise ValueError
        if (
            protocol["capture_kind"] != "NORMALIZED_CALLBACK_ARRIVALS"
            or type(protocol["symbols"]) is not list
            or type(protocol["max_bytes"]) is not int or not 32768 <= protocol["max_bytes"] <= 128 * 1024 * 1024
            or type(protocol["max_row_bytes"]) is not int or protocol["max_row_bytes"] != MAX_ROW_BYTES
            or type(protocol["max_depth"]) is not int or protocol["max_depth"] != MAX_DEPTH
            or type(protocol["duration_seconds"]) not in (int, float) or not 0 < protocol["duration_seconds"] <= 24 * 3600
            or type(protocol["monotonic_start"]) not in (int, float) or type(seal["monotonic_finished"]) not in (int, float)
            or type(protocol["code_files"]) is not list or not 1 <= len(protocol["code_files"]) <= MAX_EXPLICIT_CODE_FILES
            or any(type(seal[k]) is not int or seal[k] < 0 for k in ("events", "messages", "statuses", "rejected", "ignored", "total_bytes"))
            or any(type(seal[k]) is not str or not re.fullmatch(r"[0-9a-f]{64}", seal[k]) for k in ("protocol_sha256", "last_hash", "seal_sha256"))
            or type(seal["reason"]) is not str or type(seal["status"]) is not str
        ):
            raise ValueError
        symbols = _symbols(protocol["symbols"])
        if list(symbols) != protocol["symbols"]:
            raise ValueError
        if seal["protocol_sha256"] != _hash(protocol_raw):
            raise ValueError
        if seal["seal_sha256"] != _hash(_encoded({k: v for k, v in seal.items() if k != "seal_sha256"})):
            raise ValueError
        started, deadline = _utc(protocol["started_at"]), _utc(protocol["deadline"])
        mono_start = _number(protocol["monotonic_start"])
        if (deadline - started).total_seconds() != protocol["duration_seconds"]:
            raise ValueError
        mono_deadline = mono_start + protocol["duration_seconds"]
        expected_paths = {"protocol.json", "events.jsonl", "seal.json"}
        for code in protocol["code_files"]:
            if (
                type(code) is not dict or set(code) != {"path", "bytes", "sha256"}
                or type(code["path"]) is not str or type(code["bytes"]) is not int or not 0 <= code["bytes"] <= MAX_CODE_BYTES
                or type(code["sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", code["sha256"])
            ):
                raise ValueError
            name = _code_name(code["path"].removeprefix("code/"))
            relative = "code/" + name
            if code["path"] != relative or relative in expected_paths:
                raise ValueError
            expected_paths.add(relative)
            target = root / relative
            if target.is_symlink() or target.stat().st_size != code["bytes"] or target.stat().st_size > MAX_CODE_BYTES:
                raise ValueError
            if _hash(_bounded_read(target, MAX_CODE_BYTES)) != code["sha256"]:
                raise ValueError
        actual_files = {p.relative_to(root).as_posix(): p for p in paths if p.is_file()}
        if set(actual_files) != expected_paths or any(p.is_symlink() for p in actual_files.values()):
            raise ValueError
        total = sum(p.stat().st_size for p in actual_files.values())
        if total != seal["total_bytes"] or total > protocol["max_bytes"]:
            raise ValueError
        last_hash, count = _hash(protocol_raw), 0
        last_time, last_mono = started, mono_start
        counts = {"message": 0, "status": 0, "rejected": 0}
        with (root / "events.jsonl").open("rb") as stream:
            while raw := stream.readline(MAX_ROW_BYTES + 1):
                if len(raw) > MAX_ROW_BYTES or not raw.endswith(b"\n"):
                    raise ValueError
                row = json.loads(raw)
                if type(row) is not dict or type(row.get("seq")) is not int or type(row.get("monotonic_seconds")) not in (int, float):
                    raise ValueError
                at, mono = _utc(row["received_at"]), _number(row["monotonic_seconds"])
                if not last_time <= at < deadline or not last_mono <= mono < mono_deadline:
                    raise ValueError
                if row["seq"] != count + 1 or row["prev_hash"] != last_hash:
                    raise ValueError
                if row["hash"] != _hash(_encoded({k: v for k, v in row.items() if k != "hash"})):
                    raise ValueError
                base = {"seq", "received_at", "monotonic_seconds", "prev_hash", "hash", "kind"}
                if row["kind"] == "message":
                    if set(row) != base | {"message"} or sanitize_message(row["message"], symbols) != row["message"]:
                        raise ValueError
                    if "journal_rejection" in row["message"] or _utc(row["message"]["data"]["timestamp"]) > at:
                        raise ValueError
                elif row["kind"] == "status":
                    if set(row) != base | {"status"} or row["status"] not in STATUSES:
                        raise ValueError
                elif row["kind"] == "rejected":
                    if set(row) != base | {"code"} or row["code"] not in REJECTIONS:
                        raise ValueError
                else:
                    raise ValueError
                counts[row["kind"]] += 1
                count, last_hash, last_time, last_mono = count + 1, row["hash"], at, mono
        if (
            count != seal["events"] or last_hash != seal["last_hash"]
            or any(counts[k] != seal[v] for k, v in (("message", "messages"), ("status", "statuses"), ("rejected", "rejected")))
            or _utc(seal["finished_at"]) < last_time or _number(seal["monotonic_finished"]) < last_mono
            or FINISH_STATUS.get(seal["reason"]) != seal["status"]
        ):
            raise ValueError
        if seal["status"] == "COMPLETE" and not (
            _utc(seal["finished_at"]) >= deadline or seal["monotonic_finished"] >= mono_deadline
        ):
            raise ValueError
        basis = "UTC" if _utc(seal["finished_at"]) >= deadline else "MONOTONIC" if _number(seal["monotonic_finished"]) >= mono_deadline else None
        if seal["deadline_basis"] != basis:
            raise ValueError
        return {"verified": True, "status": seal["status"], "reason": seal["reason"],
                "events": count, "messages": counts["message"], "rejected": counts["rejected"],
                "bytes": total, "market_feed_complete": False, "execution_verified": False}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, JournalError):
        raise JournalError("JOURNAL_VERIFICATION_FAILED") from None
