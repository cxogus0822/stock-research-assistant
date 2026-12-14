"""Immutable offline Toss candle-history bundles; no collection or runtime activation.

The manifest pins the ordered page chain, exact decoded response body bytes,
public request metadata and receipt timestamps. Every load rederives the report.
Local hashes establish consistency, not a provider signature or trusted clock.
"""
from __future__ import annotations

import fcntl
import os
from dataclasses import dataclass
from uuid import uuid4

from backend.app import noise_evidence_archive as fs
from backend.app import noise_toss_history as history

VERSION = "noise-toss-history-archive-v1"
MAX_PAGES = 128
MAX_TOTAL_RAW = 32 * 1024 * 1024
MAX_MANIFEST = 64 * 1024


class NoiseTossArchiveError(fs.NoiseEvidenceError):
    """Archive validation errors; shared filesystem errors retain their fixed codes."""


def _fail(code):
    raise NoiseTossArchiveError("NOISE_TOSS_ARCHIVE_" + code)


def _page_limit(value):
    if type(value) is not int or not 1 <= value <= MAX_PAGES:
        _fail("PAGE_LIMIT_INVALID")
    return value


def _freeze_captures(captures, max_pages):
    """Copy metadata to bytes before deriving or writing anything; bodies are immutable."""
    _page_limit(max_pages)
    if type(captures) is not list or not 1 <= len(captures) <= max_pages:
        _fail("CAPTURES_INVALID")
    pairs, copied, descriptors, total = [], [], [], 0
    for capture in captures:
        if type(capture) is not dict or set(capture) != {"schema_version", "request", "response", "raw"}:
            _fail("CAPTURES_INVALID")
        raw = capture["raw"]
        if type(raw) is not bytes or not 0 < len(raw) <= fs.MAX_RAW:
            _fail("SIZE_INVALID")
        total += len(raw)
        if total > MAX_TOTAL_RAW:
            _fail("TOTAL_SIZE_INVALID")
        receipt = fs._json({key: capture[key] for key in ("schema_version", "request", "response")})
        metadata = fs._decode(receipt, fs.MAX_RECEIPT)
        copied.append({**metadata, "raw": raw})
        pairs.append((raw, receipt))
        descriptors.append(dict(raw_sha256=fs._hash(raw), receipt_sha256=fs._hash(receipt),
                                raw_size=len(raw), receipt_size=len(receipt)))
    return copied, tuple(pairs), descriptors


def _derive(captures, *, symbol, interval, start, before, as_of, max_pages):
    report = history.validate_history(captures, symbol=symbol, interval=interval,
                                      start=fs._time(start), before=fs._time(before),
                                      as_of=fs._time(as_of), max_pages=max_pages)
    if type(report) is not dict or report.get("runtime_eligible") is not False:
        _fail("REPORT_INVALID")
    raw = fs._json(report)
    if not 0 < len(raw) <= fs.MAX_REPORT:
        _fail("SIZE_INVALID")
    return raw


@dataclass(frozen=True)
class TossHistoryArchive:
    archive_id: str
    _report_bytes: bytes
    _capture_pairs: tuple[tuple[bytes, bytes], ...]

    def report(self):
        """Return a fresh JSON tree; archive internals remain immutable."""
        return fs._decode(self._report_bytes, fs.MAX_REPORT)

    def captures(self):
        """Return copied public metadata and immutable original body bytes in page order."""
        return [{**fs._decode(receipt, fs.MAX_RECEIPT), "raw": raw}
                for raw, receipt in self._capture_pairs]


def _load(parent, name, archive_id, *, as_of):
    with fs._subdirectory(parent, name) as directory:
        if set(os.listdir(directory)) != {"manifest.json", "report.json", "raw", "receipts"}:
            _fail("FILES_INVALID")
        manifest_raw = fs._read(directory, "manifest.json", MAX_MANIFEST)
        if fs._hash(manifest_raw) != archive_id:
            _fail("MANIFEST_HASH_MISMATCH")
        manifest = fs._decode(manifest_raw, MAX_MANIFEST)
        if (type(manifest) is not dict or set(manifest) != {
                "schema_version", "version", "history_version", "symbol", "interval", "start", "before",
                "evaluated_at", "max_pages", "captures", "report_sha256"}
                or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
                or manifest["version"] != VERSION or manifest["history_version"] != history.VERSION
                or manifest_raw != fs._json(manifest)):
            _fail("MANIFEST_INVALID")
        _page_limit(manifest["max_pages"])
        if (type(manifest["captures"]) is not list
                or not 1 <= len(manifest["captures"]) <= manifest["max_pages"]):
            _fail("MANIFEST_INVALID")
        evaluated = fs._time(manifest["evaluated_at"])
        if evaluated > fs._time(as_of):
            _fail("NOT_YET_AVAILABLE")
        for field in ("start", "before", "evaluated_at"):
            if manifest[field] != fs._time(manifest[field]).isoformat():
                _fail("MANIFEST_INVALID")
        total = 0
        for item in manifest["captures"]:
            if type(item) is not dict or set(item) != {"raw_sha256", "receipt_sha256", "raw_size", "receipt_size"}:
                _fail("MANIFEST_INVALID")
            for key, limit in (("raw_size", fs.MAX_RAW), ("receipt_size", fs.MAX_RECEIPT)):
                if type(item[key]) is not int or not 0 < item[key] <= limit:
                    _fail("SIZE_INVALID")
            total += item["raw_size"]
            if total > MAX_TOTAL_RAW:
                _fail("TOTAL_SIZE_INVALID")
            fs._digest(item["raw_sha256"])
            fs._digest(item["receipt_sha256"])
        captures = []
        with fs._subdirectory(directory, "raw") as raw_dir, fs._subdirectory(directory, "receipts") as receipt_dir:
            expected_raw, expected_receipts = set(), set()
            for item in manifest["captures"]:
                raw_name, receipt_name = item["raw_sha256"] + ".json", item["receipt_sha256"] + ".json"
                raw = fs._read(raw_dir, raw_name, fs.MAX_RAW)
                receipt = fs._read(receipt_dir, receipt_name, fs.MAX_RECEIPT)
                if (len(raw) != item["raw_size"] or len(receipt) != item["receipt_size"]
                        or fs._hash(raw) != item["raw_sha256"] or fs._hash(receipt) != item["receipt_sha256"]):
                    _fail("CONTENT_HASH_MISMATCH")
                metadata = fs._decode(receipt, fs.MAX_RECEIPT)
                if (type(metadata) is not dict or set(metadata) != {"schema_version", "request", "response"}
                        or receipt != fs._json(metadata)):
                    _fail("RECEIPT_INVALID")
                captures.append({**metadata, "raw": raw})
                expected_raw.add(raw_name)
                expected_receipts.add(receipt_name)
            if set(os.listdir(raw_dir)) != expected_raw or set(os.listdir(receipt_dir)) != expected_receipts:
                _fail("FILES_INVALID")
        copied, pairs, descriptors = _freeze_captures(captures, manifest["max_pages"])
        derived = _derive(copied, symbol=manifest["symbol"], interval=manifest["interval"],
                          start=manifest["start"], before=manifest["before"], as_of=evaluated,
                          max_pages=manifest["max_pages"])
        report = fs._read(directory, "report.json", fs.MAX_REPORT)
        if (descriptors != manifest["captures"] or report != derived
                or fs._hash(report) != fs._digest(manifest["report_sha256"])):
            _fail("DERIVATION_MISMATCH")
        return TossHistoryArchive(archive_id, report, pairs)


def load_toss_history(base, archive_id, *, as_of):
    """Read-only reload of every page, receipt and derived report; never repairs files."""
    fs._digest(archive_id)
    cutoff = fs._time(as_of)
    with fs._directory(base) as parent:
        return _load(parent, archive_id, archive_id, as_of=cutoff)


def publish_toss_history(base, captures, *, symbol, interval, start, before, as_of, max_pages=MAX_PAGES):
    """Validate and snapshot first, then publish once without replacing existing evidence.

    Valid partial histories remain useful evidence and retain their incomplete
    coverage report. Failed stages remain private and are never adopted as archives.
    """
    copied, pairs, descriptors = _freeze_captures(captures, max_pages)
    start, before, evaluated = fs._time(start), fs._time(before), fs._time(as_of)
    report = _derive(copied, symbol=symbol, interval=interval, start=start, before=before,
                     as_of=evaluated, max_pages=max_pages)
    manifest = dict(schema_version=1, version=VERSION, history_version=history.VERSION,
                    symbol=symbol, interval=interval, start=start.isoformat(), before=before.isoformat(),
                    evaluated_at=evaluated.isoformat(), max_pages=max_pages, captures=descriptors,
                    report_sha256=fs._hash(report))
    manifest_raw = fs._json(manifest)
    if len(manifest_raw) > MAX_MANIFEST:
        _fail("SIZE_INVALID")
    archive_id = fs._hash(manifest_raw)
    with fs._directory(base, create=True) as parent:
        try:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _fail("WRITER_BUSY")
        if archive_id in os.listdir(parent):
            _fail("ALREADY_EXISTS")
        stage = ".stage-toss-" + uuid4().hex
        os.mkdir(stage, 0o700, dir_fd=parent)
        with fs._subdirectory(parent, stage) as directory:
            for name in ("raw", "receipts"):
                os.mkdir(name, 0o700, dir_fd=directory)
            with fs._subdirectory(directory, "raw") as raw_dir, fs._subdirectory(directory, "receipts") as receipt_dir:
                seen_raw, seen_receipts = set(), set()
                for raw, receipt in pairs:
                    raw_name, receipt_name = fs._hash(raw) + ".json", fs._hash(receipt) + ".json"
                    if raw_name not in seen_raw:
                        fs._write(raw_dir, raw_name, raw)
                        seen_raw.add(raw_name)
                    if receipt_name not in seen_receipts:
                        fs._write(receipt_dir, receipt_name, receipt)
                        seen_receipts.add(receipt_name)
                os.fsync(raw_dir)
                os.fsync(receipt_dir)
            fs._write(directory, "report.json", report)
            fs._write(directory, "manifest.json", manifest_raw)
            os.fsync(directory)
        result = _load(parent, stage, archive_id, as_of=evaluated)
        fs._rename_new(parent, stage, archive_id)
        os.fsync(parent)
        return result
