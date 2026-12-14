"""Private immutable target-day action evidence, with offline raw rederivation.

Hashes establish local consistency, not provider signatures or trusted clocks.
Historical reports remain readable after expiry; evaluate() derives a new,
bounded observation at its requested cutoff. No collection or runtime activation.
"""
from __future__ import annotations

import fcntl
import os
from dataclasses import dataclass
from uuid import uuid4

from backend.app import noise_evidence_archive as fs
from backend.app import noise_target_actions as actions

VERSION = "noise-actions-archive-v1"
MAX_RAW = actions.MAX_BYTES
MAX_TOTAL_RAW = 16 * 1024 * 1024
MAX_CAPTURES = 53
MAX_MANIFEST = 64 * 1024
_DESCRIPTOR_KEYS = {"source", "page", "raw_sha256", "receipt_sha256", "raw_size", "receipt_size"}
_MANIFEST_KEYS = {"schema_version", "version", "parser_version", "yahoo_parser_version",
                  "merger_version", "policy", "policy_sha256", "symbol", "day",
                  "evaluated_at", "captures", "report_sha256"}


class NoiseActionsArchiveError(fs.NoiseEvidenceError):
    """Fixed archive errors; shared filesystem/parser errors retain their codes."""


def _fail(code):
    raise NoiseActionsArchiveError("NOISE_ACTIONS_ARCHIVE_" + code)


def _versions():
    return dict(version=VERSION, parser_version=actions.VERSION,
                yahoo_parser_version=actions.YAHOO_VERSION, merger_version=actions.MERGE_VERSION,
                policy=actions.POLICY,
                policy_sha256=fs._hash(fs._json(dict(policy=actions.POLICY,
                                                     parameters=actions.POLICY_PARAMETERS))))


def _layout(descriptors):
    if type(descriptors) is not list or not 3 <= len(descriptors) <= MAX_CAPTURES:
        _fail("CAPTURES_INVALID")
    roles = []
    for item in descriptors:
        if type(item) is not dict or set(item) != _DESCRIPTOR_KEYS:
            _fail("MANIFEST_INVALID")
        source, page = item["source"], item["page"]
        if (type(source) is not str or source not in {"nyse", "nyse_recheck", "yahoo", "issuer"}
                or source in {"nyse", "nyse_recheck"} and type(page) is not int
                or source in {"yahoo", "issuer"} and page is not None):
            _fail("ROLE_INVALID")
        roles.append((source, page))
    count = sum(source == "nyse" for source, _ in roles)
    expected = [("nyse", page) for page in range(1, count + 1)]
    if count > 1:
        expected.append(("nyse_recheck", 1))
    expected.extend([("yahoo", None), ("issuer", None)])
    if not 1 <= count <= actions.MAX_PAGES or roles != expected:
        _fail("ROLE_INVALID")


def _freeze(nyse_pages, yahoo_capture, issuer_capture, nyse_recheck):
    """Snapshot all caller-owned metadata before any derivation or filesystem work."""
    if type(nyse_pages) is not list or not 1 <= len(nyse_pages) <= actions.MAX_PAGES:
        _fail("CAPTURES_INVALID")
    entries = [("nyse", page, pair) for page, pair in enumerate(nyse_pages, 1)]
    if nyse_recheck is not None:
        entries.append(("nyse_recheck", 1, nyse_recheck))
    entries.extend([("yahoo", None, yahoo_capture), ("issuer", None, issuer_capture)])
    if len(entries) > MAX_CAPTURES:
        _fail("CAPTURES_INVALID")
    rows, descriptors, total = [], [], 0
    for source, page, pair in entries:
        if type(pair) not in (tuple, list) or len(pair) != 2:
            _fail("CAPTURES_INVALID")
        raw, metadata = pair
        if type(raw) is not bytes or not 0 < len(raw) <= MAX_RAW:
            _fail("SIZE_INVALID")
        total += len(raw)
        if total > MAX_TOTAL_RAW:
            _fail("TOTAL_SIZE_INVALID")
        if type(metadata) is not dict or set(metadata) != actions.RECEIPT_KEYS:
            _fail("RECEIPT_INVALID")
        receipt = fs._json(metadata)
        fs._decode(receipt, fs.MAX_RECEIPT)
        rows.append((source, page, raw, receipt))
        descriptors.append(dict(source=source, page=page, raw_sha256=fs._hash(raw),
                                receipt_sha256=fs._hash(receipt), raw_size=len(raw), receipt_size=len(receipt)))
    _layout(descriptors)
    return tuple(rows), descriptors


def _captures(rows):
    result = dict(nyse_pages=[], nyse_recheck=None)
    for source, _, raw, receipt in rows:
        pair = (raw, fs._decode(receipt, fs.MAX_RECEIPT))
        if source == "nyse":
            result["nyse_pages"].append(pair)
        else:
            key = source if source == "nyse_recheck" else source + "_capture"
            result[key] = pair
    return result


def _derive(rows, *, day, as_of):
    cutoff = fs._time(as_of)
    report = actions.derive_target_actions(**_captures(rows), day=day, as_of=cutoff)
    if (type(report) is not dict or report.get("runtime_eligible") is not False
            or report.get("entry_authorized") is not False or report.get("policy") != actions.POLICY
            or report.get("symbol") != "SOXL" or report.get("day") != day
            or report.get("as_of") != cutoff.isoformat()
            or type(report.get("usable_for_paper_context")) is not bool):
        _fail("REPORT_INVALID")
    raw = fs._json(report)
    if not 0 < len(raw) <= fs.MAX_REPORT:
        _fail("SIZE_INVALID")
    return raw


@dataclass(frozen=True)
class ActionsArchive:
    archive_id: str
    _day: str
    _evaluated_at: str
    _report_bytes: bytes
    _capture_rows: tuple[tuple[str, int | None, bytes, bytes], ...]

    def report(self):
        """Copy of the report at publication's explicit historical cutoff."""
        return fs._decode(self._report_bytes, fs.MAX_REPORT)

    def captures(self):
        """Fresh input dict for derive/publish; bodies are immutable original bytes."""
        return _captures(self._capture_rows)

    def evaluate(self, *, as_of):
        """Rederive stored raw inputs; expiry blocks readiness, not historical reads."""
        cutoff = fs._time(as_of)
        if cutoff < fs._time(self._evaluated_at):
            _fail("NOT_YET_AVAILABLE")
        return fs._decode(_derive(self._capture_rows, day=self._day, as_of=cutoff), fs.MAX_REPORT)


def _load(parent, name, archive_id, *, as_of):
    with fs._subdirectory(parent, name) as directory:
        if set(os.listdir(directory)) != {"manifest.json", "report.json", "raw", "receipts"}:
            _fail("FILES_INVALID")
        manifest_raw = fs._read(directory, "manifest.json", MAX_MANIFEST)
        if fs._hash(manifest_raw) != archive_id:
            _fail("MANIFEST_HASH_MISMATCH")
        manifest = fs._decode(manifest_raw, MAX_MANIFEST)
        if (type(manifest) is not dict or set(manifest) != _MANIFEST_KEYS
                or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
                or any(manifest[key] != value for key, value in _versions().items())
                or manifest["symbol"] != "SOXL" or manifest_raw != fs._json(manifest)):
            _fail("MANIFEST_INVALID")
        evaluated = fs._time(manifest["evaluated_at"])
        if manifest["evaluated_at"] != evaluated.isoformat():
            _fail("MANIFEST_INVALID")
        if evaluated > fs._time(as_of):
            _fail("NOT_YET_AVAILABLE")
        _layout(manifest["captures"])
        total = 0
        for item in manifest["captures"]:
            for key, limit in (("raw_size", MAX_RAW), ("receipt_size", fs.MAX_RECEIPT)):
                if type(item[key]) is not int or not 0 < item[key] <= limit:
                    _fail("SIZE_INVALID")
            total += item["raw_size"]
            if total > MAX_TOTAL_RAW:
                _fail("TOTAL_SIZE_INVALID")
            fs._digest(item["raw_sha256"])
            fs._digest(item["receipt_sha256"])
        rows = []
        with fs._subdirectory(directory, "raw") as raw_dir, fs._subdirectory(directory, "receipts") as receipt_dir:
            expected_raw, expected_receipts = set(), set()
            for item in manifest["captures"]:
                raw_name, receipt_name = item["raw_sha256"] + ".body", item["receipt_sha256"] + ".json"
                raw = fs._read(raw_dir, raw_name, MAX_RAW)
                receipt = fs._read(receipt_dir, receipt_name, fs.MAX_RECEIPT)
                if (len(raw) != item["raw_size"] or len(receipt) != item["receipt_size"]
                        or fs._hash(raw) != item["raw_sha256"] or fs._hash(receipt) != item["receipt_sha256"]):
                    _fail("CONTENT_HASH_MISMATCH")
                metadata = fs._decode(receipt, fs.MAX_RECEIPT)
                if (type(metadata) is not dict or set(metadata) != actions.RECEIPT_KEYS
                        or receipt != fs._json(metadata)):
                    _fail("RECEIPT_INVALID")
                rows.append((item["source"], item["page"], raw, receipt))
                expected_raw.add(raw_name)
                expected_receipts.add(receipt_name)
            if set(os.listdir(raw_dir)) != expected_raw or set(os.listdir(receipt_dir)) != expected_receipts:
                _fail("FILES_INVALID")
        rows = tuple(rows)
        # Re-run publisher preflight as well as the raw parser, without trusting
        # descriptor role flags or a rehashed edited derived report.
        copied_rows, descriptors = _freeze(**_captures(rows))
        derived = _derive(copied_rows, day=manifest["day"], as_of=evaluated)
        report = fs._read(directory, "report.json", fs.MAX_REPORT)
        if (descriptors != manifest["captures"] or report != derived
                or fs._hash(report) != fs._digest(manifest["report_sha256"])):
            _fail("DERIVATION_MISMATCH")
        return ActionsArchive(archive_id, manifest["day"], evaluated.isoformat(), report, copied_rows)


def load_actions(base, archive_id, *, as_of):
    """Read-only verification at original cutoff; old expired reports stay readable."""
    fs._digest(archive_id)
    cutoff = fs._time(as_of)
    with fs._directory(base) as parent:
        return _load(parent, archive_id, archive_id, as_of=cutoff)


def publish_actions(base, nyse_pages, yahoo_capture, issuer_capture, *, day, as_of, nyse_recheck=None):
    """Publish one validated snapshot without overwrite; insufficient policy is archivable.

    Failed staging directories remain private and are never adopted as bundles.
    Supplied metadata is frozen before any filesystem call. There is no latest
    pointer or service activation side effect.
    """
    rows, descriptors = _freeze(nyse_pages, yahoo_capture, issuer_capture, nyse_recheck)
    evaluated = fs._time(as_of)
    report = _derive(rows, day=day, as_of=evaluated)
    manifest = dict(schema_version=1, **_versions(), symbol="SOXL", day=day,
                    evaluated_at=evaluated.isoformat(), captures=descriptors, report_sha256=fs._hash(report))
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
        stage = ".stage-actions-" + uuid4().hex
        os.mkdir(stage, 0o700, dir_fd=parent)
        with fs._subdirectory(parent, stage) as directory:
            for name in ("raw", "receipts"):
                os.mkdir(name, 0o700, dir_fd=directory)
            with fs._subdirectory(directory, "raw") as raw_dir, fs._subdirectory(directory, "receipts") as receipt_dir:
                seen_raw, seen_receipts = set(), set()
                for _, _, raw, receipt in rows:
                    raw_name, receipt_name = fs._hash(raw) + ".body", fs._hash(receipt) + ".json"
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
