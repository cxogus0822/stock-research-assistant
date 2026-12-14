"""Offline raw-to-derived evidence bundles. No broker, credentials or networking.

Content hashes prove local consistency, not that a provider signed a response
or that a collector's clock was truthful. Yahoo bundles deliberately cannot
produce a live NoiseAreaContext: their price basis is not unadjusted USD.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from backend.app.market import calendar
from backend.app.noise_yahoo_parser import VERSION as PARSER_VERSION
from backend.app.noise_yahoo_parser import parse_yahoo

VERSION = "noise-evidence-archive-v1"
MAX_RAW = 20 * 1024 * 1024
MAX_RECEIPT = 64 * 1024
MAX_REPORT = 20 * 1024 * 1024
_DIGEST = re.compile(r"[a-f0-9]{64}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class NoiseEvidenceError(ValueError):
    pass


def _fail(code):
    raise NoiseEvidenceError("NOISE_EVIDENCE_" + code)


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False).encode()
    except (ValueError, TypeError, OverflowError, RecursionError):
        _fail("JSON_INVALID")


def _decode(raw, limit):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail("JSON_INVALID")
            result[key] = value
        return result

    if type(raw) is not bytes or not 0 < len(raw) <= limit:
        _fail("SIZE_INVALID")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                           parse_constant=lambda _: _fail("JSON_INVALID"))
        # Also reject numeric exponents that overflow to infinity.
        _json(value)
        return value
    except (ValueError, UnicodeError, TypeError, OverflowError, RecursionError):
        _fail("JSON_INVALID")


def _time(value):
    try:
        if type(value) is str:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError
        return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        _fail("TIME_INVALID")


def _digest(value):
    if type(value) is not str or not _DIGEST.fullmatch(value):
        _fail("DIGEST_INVALID")
    return value


def _private(info, *, directory=False, private=True):
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    forbidden = 0o077 if private else 0o022
    if (not correct_type or info.st_uid != os.getuid() or info.st_mode & forbidden
            or not directory and info.st_nlink != 1):
        _fail("FILE_INVALID")


@contextmanager
def _directory(path, *, create=False, private=True):
    """Pin every path component; no symlink resolution or path reopen for reads."""
    path = Path(os.path.abspath(path))
    fd = os.open("/", _DIR_FLAGS)
    try:
        for index, part in enumerate(path.parts[1:]):
            if create and index == len(path.parts) - 2:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        _private(os.fstat(fd), directory=True, private=private)
        yield fd
        current = os.stat(path, follow_symlinks=False)
        pinned = os.fstat(fd)
        if (current.st_dev, current.st_ino) != (pinned.st_dev, pinned.st_ino):
            _fail("DIRECTORY_CHANGED")
    except OSError:
        _fail("FILESYSTEM_INVALID")
    finally:
        os.close(fd)


@contextmanager
def _subdirectory(parent, name, *, private=True):
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        _private(os.fstat(fd), directory=True, private=private)
        yield fd
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        pinned = os.fstat(fd)
        if (after.st_dev, after.st_ino) != (pinned.st_dev, pinned.st_ino):
            _fail("DIRECTORY_CHANGED")
    finally:
        os.close(fd)


def _read(parent, name, limit, *, private=True):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(fd)
        _private(before, private=private)
        if not 0 < before.st_size <= limit:
            _fail("SIZE_INVALID")
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns) or size != before.st_size:
            _fail("FILE_CHANGED")
        _private(after, private=private)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write(parent, name, raw):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600, dir_fd=parent)
    try:
        view = memoryview(raw)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                _fail("WRITE_FAILED")
            view = view[count:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _derive(captures, *, symbol, day, as_of):
    if type(symbol) is not str or symbol not in {"SOXL", "TQQQ"} or type(day) is not str:
        _fail("TARGET_INVALID")
    try:
        if date.fromisoformat(day).isoformat() != day or not calendar().is_session(day):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        _fail("TARGET_INVALID")
    if type(captures) is not list or len(captures) != 2:
        _fail("CAPTURES_INVALID")
    parsed, descriptors = {}, []
    for capture in captures:
        if type(capture) not in (list, tuple) or len(capture) != 2:
            _fail("CAPTURES_INVALID")
        raw, receipt_raw = capture
        receipt = _decode(receipt_raw, MAX_RECEIPT)
        result = parse_yahoo(raw, receipt, as_of=_time(as_of))
        interval = result["interval"]
        if result["symbol"] != symbol or interval in parsed:
            _fail("CAPTURES_INVALID")
        parsed[interval] = result
        descriptors.append(dict(raw_sha256=_hash(raw), receipt_sha256=_hash(receipt_raw),
                                raw_size=len(raw), receipt_size=len(receipt_raw)))
    if set(parsed) != {"5m", "1d"}:
        _fail("CAPTURES_INVALID")
    previous = str(calendar().previous_session(day).date())
    sessions = [item for item in parsed["5m"]["sessions"] if item["day"] < day][-14:]
    daily = [item for item in parsed["1d"]["daily"] if item["date"] < day]
    reasons = ["PRICE_BASIS_NOT_ATTESTED", "CORPORATE_ACTION_COMPLETENESS_NOT_ATTESTED"]
    if len(sessions) != 14:
        reasons.append("FOURTEEN_COMPLETE_SESSIONS_REQUIRED")
    if not daily or daily[-1]["date"] != previous:
        reasons.append("PREVIOUS_DAILY_MISSING")
    selected_days = {item["day"] for item in sessions}
    omissions = ([str(value.date()) for value in calendar().sessions_in_range(sessions[0]["day"], previous)
                  if str(value.date()) not in selected_days] if sessions else [])
    return dict(schema_version=1, version=VERSION, parser_version=PARSER_VERSION,
                symbol=symbol, day=day, evaluated_at=_time(as_of).isoformat(),
                price_basis="yahoo_chart_quote_usd", runtime_eligible=False, refusal_reasons=reasons,
                sessions=sessions, daily=daily,
                omitted_seed_days=omissions, sources=parsed), sorted(descriptors, key=lambda item: item["receipt_sha256"])


@dataclass(frozen=True)
class EvidenceArchive:
    archive_id: str
    _report_bytes: bytes

    def report(self):
        """Return a copy, never a mutable reference to verified input."""
        return json.loads(self._report_bytes)

    def runtime_context(self):
        # No caller-supplied basis label or 'verified' override exists.
        _fail("PRICE_BASIS_NOT_ATTESTED")


def _load(parent, name, archive_id, *, as_of):
    with _subdirectory(parent, name) as directory:
        if set(os.listdir(directory)) != {"manifest.json", "report.json", "raw", "receipts"}:
            _fail("FILES_INVALID")
        manifest_raw = _read(directory, "manifest.json", MAX_RECEIPT)
        if _hash(manifest_raw) != archive_id:
            _fail("MANIFEST_HASH_MISMATCH")
        manifest = _decode(manifest_raw, MAX_RECEIPT)
        if (type(manifest) is not dict or set(manifest) != {
                "schema_version", "version", "parser_version", "symbol", "day", "evaluated_at", "captures", "report_sha256"}
                or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
                or manifest["version"] != VERSION or manifest["parser_version"] != PARSER_VERSION
                or type(manifest["captures"]) is not list or len(manifest["captures"]) != 2):
            _fail("MANIFEST_INVALID")
        if _time(manifest["evaluated_at"]) > _time(as_of):
            _fail("NOT_YET_AVAILABLE")
        captures = []
        with _subdirectory(directory, "raw") as raw_dir, _subdirectory(directory, "receipts") as receipt_dir:
            expected_raw, expected_receipts = set(), set()
            for item in manifest["captures"]:
                if type(item) is not dict or set(item) != {"raw_sha256", "receipt_sha256", "raw_size", "receipt_size"}:
                    _fail("MANIFEST_INVALID")
                for key, maximum in (("raw_size", MAX_RAW), ("receipt_size", MAX_RECEIPT)):
                    if type(item[key]) is not int or not 0 < item[key] <= maximum:
                        _fail("SIZE_INVALID")
                raw_name = _digest(item["raw_sha256"]) + ".json"
                receipt_name = _digest(item["receipt_sha256"]) + ".json"
                raw, receipt = _read(raw_dir, raw_name, MAX_RAW), _read(receipt_dir, receipt_name, MAX_RECEIPT)
                if (len(raw) != item["raw_size"] or len(receipt) != item["receipt_size"]
                        or _hash(raw) != item["raw_sha256"] or _hash(receipt) != item["receipt_sha256"]):
                    _fail("CONTENT_HASH_MISMATCH")
                captures.append((raw, receipt))
                expected_raw.add(raw_name)
                expected_receipts.add(receipt_name)
            if set(os.listdir(raw_dir)) != expected_raw or set(os.listdir(receipt_dir)) != expected_receipts:
                _fail("FILES_INVALID")
        report, descriptors = _derive(captures, symbol=manifest["symbol"], day=manifest["day"],
                                      as_of=manifest["evaluated_at"])
        report_raw = _read(directory, "report.json", MAX_REPORT)
        if (descriptors != manifest["captures"] or report_raw != _json(report)
                or _hash(report_raw) != _digest(manifest["report_sha256"])):
            _fail("DERIVATION_MISMATCH")
        return EvidenceArchive(archive_id, report_raw)


def load_evidence(base, archive_id, *, as_of):
    """Read-only load, pinned to the manifest's content hash, with raw rederivation."""
    _digest(archive_id)
    with _directory(base) as parent:
        return _load(parent, archive_id, archive_id, as_of=as_of)


def _rename_new(parent, stage, destination):
    # Linux publication with RENAME_NOREPLACE, even against noncooperating writers.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, stage.encode(), parent, destination.encode(), 1):
        if ctypes.get_errno() == errno.EEXIST:
            _fail("ALREADY_EXISTS")
        _fail("PUBLISH_FAILED")


def publish_evidence(base, captures, *, symbol, day, as_of):
    """Preserve exact raw and receipt bytes; derive, validate, then publish once.

    Failed staging directories remain for inspection and are never treated as
    published archives. This does not collect data or claim live availability.
    """
    report, descriptors = _derive(captures, symbol=symbol, day=day, as_of=as_of)
    report_raw = _json(report)
    if len(report_raw) > MAX_REPORT:
        _fail("SIZE_INVALID")
    manifest = dict(schema_version=1, version=VERSION, parser_version=PARSER_VERSION,
                    symbol=symbol, day=day, evaluated_at=report["evaluated_at"],
                    captures=descriptors, report_sha256=_hash(report_raw))
    manifest_raw = _json(manifest)
    archive_id = _hash(manifest_raw)
    with _directory(base, create=True) as parent:
        # Lock the root inode: no mutable lock-file alias or stale PID recovery.
        try:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _fail("WRITER_BUSY")
        if archive_id in os.listdir(parent):
            _fail("ALREADY_EXISTS")
        stage = ".stage-" + uuid4().hex
        os.mkdir(stage, 0o700, dir_fd=parent)
        with _subdirectory(parent, stage) as directory:
            for name in ("raw", "receipts"):
                os.mkdir(name, 0o700, dir_fd=directory)
            with _subdirectory(directory, "raw") as raw_dir, _subdirectory(directory, "receipts") as receipt_dir:
                for raw, receipt in captures:
                    _write(raw_dir, _hash(raw) + ".json", raw)
                    _write(receipt_dir, _hash(receipt) + ".json", receipt)
                os.fsync(raw_dir)
                os.fsync(receipt_dir)
            _write(directory, "report.json", report_raw)
            _write(directory, "manifest.json", manifest_raw)
            os.fsync(directory)
        result = _load(parent, stage, archive_id, as_of=as_of)
        _rename_new(parent, stage, archive_id)
        os.fsync(parent)
        return result


def read_yahoo_captures(source_root, symbol, *, as_of):
    """Copy the latest two eligible local receipts, without fetching or restamping.

    The research collector uses ordinary owner-writable files. Import permits
    read access by others, but rejects symlinks, hardlinks and other writers.
    Original manifest line bytes, including their newline, are retained.
    """
    if type(symbol) is not str or symbol not in {"SOXL", "TQQQ"}:
        _fail("TARGET_INVALID")
    cutoff, previous, selected = _time(as_of), None, {}
    with _directory(source_root, private=False) as source:
        raw_manifest = _read(source, "manifest.jsonl", 4 * 1024 * 1024, private=False)
        if not raw_manifest.endswith(b"\n"):
            _fail("SOURCE_MANIFEST_INCOMPLETE")
        lines = raw_manifest.splitlines(keepends=True)
        if len(lines) > 10000:
            _fail("SIZE_INVALID")
        for line in lines:
            receipt = _decode(line, MAX_RECEIPT)
            if (type(receipt) is not dict or type(receipt.get("schema_version")) is not int
                    or receipt["schema_version"] != 1 or receipt.get("provider") != "Yahoo"
                    or type(receipt.get("status")) is not str or receipt["status"] not in {"ok", "error"}
                    or type(receipt.get("symbol")) is not str or receipt["symbol"] not in {"SOXL", "TQQQ"}
                    or type(receipt.get("interval")) is not str or receipt["interval"] not in {"1d", "5m"}):
                _fail("SOURCE_MANIFEST_INVALID")
            received = _time(receipt.get("received_at"))
            if previous is not None and received <= previous:
                _fail("SOURCE_MANIFEST_ORDER_INVALID")
            previous = received
            if received <= cutoff and receipt["symbol"] == symbol and receipt["status"] == "ok":
                selected[receipt["interval"]] = (receipt, line)
        if set(selected) != {"5m", "1d"}:
            _fail("SOURCE_CAPTURES_MISSING")
        captures = []
        with _subdirectory(source, "raw", private=False) as raw_dir:
            for interval in ("5m", "1d"):
                receipt, line = selected[interval]
                name = _digest(receipt.get("data_sha256")) + ".json"
                raw = _read(raw_dir, name, MAX_RAW, private=False)
                # Validate before returning any purported collector evidence.
                parse_yahoo(raw, receipt, as_of=cutoff)
                captures.append((raw, line))
        return captures
