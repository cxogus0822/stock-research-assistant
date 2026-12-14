"""Durable, bounded observations returned by Noise PAPER collectors.

This journal records local consistency, not provider authentication, full market
coverage or execution. HTTP/JSON failures before a collector returns a capture
are outside its raw scope. No broker, network, account or order calls occur here.
The separate canonical publishers' disk usage is outside this journal's budget.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from backend.app import noise_evidence_archive as fs
from backend.app.market import calendar
from backend.app.paper_profile import _noise_boot_binding, noise_profile_metadata

VERSION = "noise-runtime-observations-v1"
DEFAULT_LIMITS = {"raw_bytes": 256 * 1024 * 1024, "metadata_bytes": 16 * 1024 * 1024,
                  "attempts": 1024, "captures": 4096}
MAX_BODY = 20 * 1024 * 1024
MAX_ACTION_BODY = 2 * 1024 * 1024
MAX_ACTION_TOTAL = 16 * 1024 * 1024
MAX_RECEIPT = 64 * 1024
MAX_REQUEST = 16 * 1024
MAX_RECORD = 4096
MAX_RESULT = 128 * 1024
SEAL_RESERVE = 1024 * 1024
MAX_SOURCE = 2 * 1024 * 1024
MAX_SOURCES_TOTAL = 16 * 1024 * 1024
STAGES = {"COLLECT", "SAVE_CAPTURE", "VALIDATE", "PUBLISH", "QUEUE", "SHUTDOWN"}


class NoiseObservationError(ValueError):
    """Only fixed local codes; never source bodies, cursors or exceptions."""


def _fail(code):
    raise NoiseObservationError("NOISE_OBSERVATION_" + code)


def utcnow():
    return datetime.now(timezone.utc)


def _time(value):
    try:
        return fs._time(value)
    except Exception:
        _fail("TIME_INVALID")


def _bytes(value, limit):
    try:
        raw = fs._json(value)
        if not 0 < len(raw) <= limit:
            _fail("METADATA_SIZE")
        # Reject non-string keys and implicit tuple/int-key conversions.
        if json.loads(raw) != value:
            _fail("METADATA_INVALID")
        return raw
    except NoiseObservationError:
        raise
    except Exception:
        _fail("METADATA_INVALID")


def _copy(value):
    return json.loads(fs._json(value))


def _digest(value):
    if type(value) is not str or re.fullmatch(r"[a-f0-9]{64}", value) is None:
        _fail("DIGEST_INVALID")
    return value


def _binding(value):
    if type(value) is not dict or set(value) != {"inputs_archive_id", "context_sha256", "day"}:
        _fail("BINDING_INVALID")
    _digest(value["inputs_archive_id"])
    _digest(value["context_sha256"])
    day = value["day"]
    if type(day) is not str or re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) is None:
        _fail("BINDING_INVALID")
    try:
        if not calendar().is_session(day):
            _fail("BINDING_INVALID")
    except Exception:
        _fail("BINDING_INVALID")
    return _copy(value)


@contextmanager
def _boot_subdirectory(parent, name):
    """Owned code paths inside an already-pinned 0700 boot; legacy umask 002.

    A group cannot traverse the enclosing private boot. Keep every child pinned
    and no-follow, and validate all code files as private single-link files.
    """
    fd = os.open(name, fs._DIR_FLAGS, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if not stat.S_ISDIR(before.st_mode) or before.st_uid != os.getuid():
            _fail("BOOT_SOURCE_INVALID")
        yield fd
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            _fail("BOOT_SOURCE_CHANGED")
    finally:
        os.close(fd)


def _source_read(directory, name):
    path = PurePosixPath(name)
    if (type(name) is not str or path.is_absolute() or str(path) != name
            or any(part in {"", ".", ".."} for part in path.parts)
            or "\\" in name or not path.parts):
        _fail("BOOT_SOURCE_INVALID")
    with ExitStack() as stack:
        # Boot audit's code directories predate this journal and may be 0755.
        current = stack.enter_context(_boot_subdirectory(directory, "code"))
        for part in path.parts[:-1]:
            current = stack.enter_context(_boot_subdirectory(current, part))
        return fs._read(current, path.name, MAX_SOURCE)


def _verify_boot(profile, directory, binding):
    if (not directory.is_absolute() or ".." in directory.parts
            or re.fullmatch(r"[a-f0-9]{32}", directory.name) is None
            or directory.parent.name != "boots"
            or directory.parent.parent.name != profile["profile_id"]):
        _fail("BOOT_INVALID")
    with fs._directory(directory) as fd:
        raw = fs._read(fd, "boot.json", 256 * 1024)
        boot = fs._decode(raw, 256 * 1024)
        expected = {"schema_version", "profile_id", "profile_sha256", "started_at", "code_sha256",
                    "capital_reinitialized", "noise_binding"}
        if (type(boot) is not dict or set(boot) != expected
                or type(boot["schema_version"]) is not int or boot["schema_version"] != 2
                or boot["profile_id"] != profile["profile_id"]
                or boot["profile_sha256"] != profile["sha256"]
                or boot["code_sha256"] != profile["code_sha256"]
                or boot["capital_reinitialized"] is not False):
            _fail("BOOT_INVALID")
        actual = _noise_boot_binding(boot["noise_binding"])
        if any(actual[key] != value for key, value in binding.items()):
            _fail("BOOT_BINDING_MISMATCH")
        _time(boot["started_at"])
        if not 1 <= len(boot["code_sha256"]) <= 96:
            _fail("BOOT_SOURCE_INVALID")
        total = 0
        for name, digest in boot["code_sha256"].items():
            source = _source_read(fd, name)
            total += len(source)
            if total > MAX_SOURCES_TOTAL or fs._hash(source) != _digest(digest):
                _fail("BOOT_SOURCE_CHANGED")
        fs._private(os.fstat(fd), directory=True)
        return raw


async def _drain(task):
    """Repeated caller cancellation cannot detach a queued or running write."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    value = task.result()  # A durable-write error takes precedence over cancellation.
    if cancelled:
        raise asyncio.CancelledError
    return value


class RuntimeObservations:
    def __init__(self, root, *, profile, boot_directory, binding, closing, limits=None):
        self._stack = ExitStack()
        self._tasks = set()
        self._lock = asyncio.Lock()
        self._loop = None
        self._closing = _time(closing)
        self._binding = _binding(binding)
        self._limits = dict(DEFAULT_LIMITS)
        self._attempts = []
        self._status = "OPEN"
        self._reason = None
        self._closed = False
        self._closing_requested = False
        self._close_task = None
        self._summary = None
        self._orphans = None
        self._raw_used = self._meta_used = self._captures_used = 0
        self._reserved_raw = self._reserved_meta = self._reserved_captures = 0
        try:
            if limits is not None:
                if type(limits) is not dict or set(limits) - set(DEFAULT_LIMITS):
                    _fail("LIMITS_INVALID")
                for key, value in limits.items():
                    if type(value) is not int or not 0 < value <= DEFAULT_LIMITS[key]:
                        _fail("LIMITS_INVALID")
                    self._limits[key] = value
            if self._limits["metadata_bytes"] <= SEAL_RESERVE + MAX_REQUEST:
                _fail("LIMITS_INVALID")
            noise_profile_metadata(profile)
            self._profile = json.loads(_bytes(profile, 256 * 1024))
            self._boot_directory = Path(boot_directory)
            self._boot_raw = _verify_boot(self._profile, self._boot_directory, self._binding)
            session_close = calendar().session_close(self._binding["day"]).to_pydatetime()
            if self._closing != session_close:
                _fail("CLOSING_INVALID")
            self._identity = dict(profile_id=self._profile["profile_id"],
                                  profile_sha256=self._profile["sha256"],
                                  boot_id=self._boot_directory.name,
                                  boot_sha256=fs._hash(self._boot_raw))
            self._root = Path(root)
            if not self._root.is_absolute() or ".." in self._root.parts:
                _fail("ROOT_INVALID")
            root_fd = self._stack.enter_context(fs._directory(self._root, create=True))
            self._root_fd = root_fd
            name = self._identity["boot_id"] + "-" + uuid4().hex
            os.mkdir(name, 0o700, dir_fd=root_fd)
            os.fsync(root_fd)
            self._directory = self._stack.enter_context(fs._subdirectory(root_fd, name))
            self._path = self._root / name
            self._inode = (os.fstat(self._directory).st_dev, os.fstat(self._directory).st_ino)
            os.mkdir("attempts", 0o700, dir_fd=self._directory)
            os.fsync(self._directory)
            self._attempt_fd = self._stack.enter_context(fs._subdirectory(self._directory, "attempts"))
            protocol = dict(schema_version=1, version=VERSION, created_at=_time(utcnow()).isoformat(),
                            identity=self._identity, binding=self._binding, closing=self._closing.isoformat(),
                            boot_directory=str(self._boot_directory), code_sha256=self._profile["code_sha256"],
                            limits=self._limits, returned_capture_only=True,
                            preparse_failure_bodies_preserved=False,
                            budget_scope="runtime_partial_raw_journal",
                            provider_authenticated=False, market_feed_complete=False,
                            execution_verified=False, performance_evidence=False)
            self._protocol_raw = _bytes(protocol, MAX_REQUEST)
            fs._write(self._directory, "protocol.json", self._protocol_raw)
            os.fsync(self._directory)
            self._meta_used += len(self._protocol_raw)
        except Exception as exc:
            try:
                self._stack.close()
            except Exception:
                pass
            if isinstance(exc, NoiseObservationError):
                raise
            raise NoiseObservationError("NOISE_OBSERVATION_SETUP_FAILED") from None

    @property
    def identity(self):
        return _copy(self._identity)

    @property
    def binding(self):
        return _copy(self._binding)

    @property
    def closing(self):
        return self._closing

    @property
    def available(self):
        return (not self._closed and not self._closing_requested and self._status == "OPEN"
                and _time(utcnow()) < self._closing)

    def _latch(self, status, reason):
        if self._status != "FAILED":
            self._status, self._reason = status, reason

    def _check_path(self):
        root = os.stat(self._root, follow_symlinks=False)
        fs._private(root, directory=True)
        pinned_root = os.fstat(self._root_fd)
        if (root.st_dev, root.st_ino) != (pinned_root.st_dev, pinned_root.st_ino):
            self._latch("FAILED", "DIRECTORY_CHANGED")
            _fail("DIRECTORY_CHANGED")
        current = os.stat(self._path, follow_symlinks=False)
        fs._private(current, directory=True)
        if (current.st_dev, current.st_ino) != self._inode:
            self._latch("FAILED", "DIRECTORY_CHANGED")
            _fail("DIRECTORY_CHANGED")
        fs._private(os.fstat(self._directory), directory=True)
        if hasattr(self, "_attempt_fd"):
            named = os.stat("attempts", dir_fd=self._directory, follow_symlinks=False)
            pinned = os.fstat(self._attempt_fd)
            fs._private(named, directory=True)
            if (named.st_dev, named.st_ino) != (pinned.st_dev, pinned.st_ino):
                self._latch("FAILED", "DIRECTORY_CHANGED")
                _fail("DIRECTORY_CHANGED")

    def _check_loop(self):
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        if loop is not self._loop:
            _fail("LOOP_CHANGED")

    async def _owned(self, function, *args, internal=False):
        self._check_loop()
        if self._closed or self._closing_requested and not internal:
            _fail("CLOSED")
        if len(self._tasks) >= 4 and not internal:
            self._latch("LIMITED", "PENDING_LIMIT")
            _fail("PENDING_LIMIT")

        async def execute():
            async with self._lock:
                try:
                    return await asyncio.to_thread(function, *args)
                except Exception as exc:
                    # Input/state errors have explicit codes; filesystem errors
                    # close admission immediately and never leak source details.
                    if isinstance(exc, NoiseObservationError):
                        raise
                    self._latch("FAILED", "STORAGE_FAILED")
                    raise NoiseObservationError("NOISE_OBSERVATION_STORAGE_FAILED") from None
        task = asyncio.create_task(execute())
        self._tasks.add(task)
        try:
            return await _drain(task)
        finally:
            self._tasks.discard(task)

    def _window(self, kind, requested_at, window, attempt_number):
        if type(kind) is not str or kind not in {"prefix", "actions"} or type(window) is not dict:
            _fail("REQUEST_INVALID")
        at = _time(requested_at)
        if at >= self._closing or at.date().isoformat() != self._binding["day"]:
            _fail("REQUEST_TIME_INVALID")
        if type(attempt_number) is not int or attempt_number not in ({1, 2} if kind == "prefix" else {1}):
            _fail("REQUEST_INVALID")
        if kind == "prefix":
            if (set(window) != {"symbol", "interval", "start", "before", "max_pages"}
                    or window["symbol"] != "SOXL" or window["interval"] != "1m"
                    or type(window["max_pages"]) is not int or window["max_pages"] != 3):
                _fail("REQUEST_INVALID")
            start, before = _time(window["start"]), _time(window["before"])
            opening = calendar().session_open(self._binding["day"]).to_pydatetime()
            if (window["start"] != start.isoformat() or window["before"] != before.isoformat()
                    or not opening < start <= before <= at):
                _fail("REQUEST_INVALID")
        elif set(window) != {"symbol", "day"} or window != {"symbol": "SOXL", "day": self._binding["day"]}:
            _fail("REQUEST_INVALID")
        return at, json.loads(_bytes(window, MAX_REQUEST))

    async def begin(self, kind, *, requested_at, window, attempt_number):
        at, window = self._window(kind, requested_at, window, attempt_number)
        return await self._owned(self._begin, kind, at, window, attempt_number)

    def _begin(self, kind, at, window, attempt_number):
        self._check_path()
        if not self.available:
            if self._status == "OPEN" and _time(utcnow()) >= self._closing:
                self._latch("LIMITED", "SESSION_CLOSED")
            _fail("UNAVAILABLE")
        raw = 3 * MAX_BODY if kind == "prefix" else MAX_ACTION_TOTAL
        count = 3 if kind == "prefix" else 53
        metadata = MAX_REQUEST + MAX_RESULT + count * (MAX_RECEIPT + MAX_RECORD)
        if (len(self._attempts) >= self._limits["attempts"]
                or self._raw_used + self._reserved_raw + raw > self._limits["raw_bytes"]
                or self._meta_used + self._reserved_meta + metadata + SEAL_RESERVE > self._limits["metadata_bytes"]
                or self._captures_used + self._reserved_captures + count > self._limits["captures"]):
            self._latch("LIMITED", "CAPACITY_LIMIT")
            _fail("CAPACITY_LIMIT")
        attempt = Attempt(self, len(self._attempts) + 1, kind, raw, metadata, count)
        self._attempts.append(attempt)
        self._reserved_raw += raw
        self._reserved_meta += metadata
        self._reserved_captures += count
        request = dict(schema_version=1, version=VERSION, attempt_id=attempt.attempt_id,
                       kind=kind, requested_at=at.isoformat(), window=window,
                       attempt_number=attempt_number, binding=self._binding,
                       returned_capture_only=True)
        attempt._request_raw = _bytes(request, MAX_REQUEST)
        os.mkdir(attempt.attempt_id, 0o700, dir_fd=self._attempt_fd)
        os.fsync(self._attempt_fd)
        with fs._subdirectory(self._attempt_fd, attempt.attempt_id) as fd:
            attempt._inode = (os.fstat(fd).st_dev, os.fstat(fd).st_ino)
            os.mkdir("captures", 0o700, dir_fd=fd)
            fs._write(fd, "request.json", attempt._request_raw)
            os.fsync(fd)
        self._charge(attempt, meta=len(attempt._request_raw))
        return attempt

    def _charge(self, attempt, *, raw=0, meta=0, captures=0):
        if raw > attempt._remaining_raw or meta > attempt._remaining_meta or captures > attempt._remaining_count:
            self._latch("LIMITED", "ATTEMPT_LIMIT")
            _fail("ATTEMPT_LIMIT")
        attempt._remaining_raw -= raw
        attempt._remaining_meta -= meta
        attempt._remaining_count -= captures
        self._reserved_raw -= raw
        self._reserved_meta -= meta
        self._reserved_captures -= captures
        self._raw_used += raw
        self._meta_used += meta
        self._captures_used += captures

    def _release(self, attempt):
        self._reserved_raw -= attempt._remaining_raw
        self._reserved_meta -= attempt._remaining_meta
        self._reserved_captures -= attempt._remaining_count
        attempt._remaining_raw = attempt._remaining_meta = attempt._remaining_count = 0

    def summary(self):
        if self._summary is not None:
            return _copy(self._summary)
        terminal = [item._terminal for item in self._attempts if item._terminal is not None]
        return dict(version=VERSION, path=str(self._path), status=self._status, reason=self._reason,
                    identity=self.identity, binding=self.binding, attempts=len(self._attempts),
                    captures=sum(len(item._records) for item in self._attempts),
                    raw_bytes=self._raw_used, metadata_bytes=self._meta_used,
                    byte_accounting="charged_before_write",
                    acknowledged_raw_bytes=sum(record["body_size"] for item in self._attempts
                                               for record, _ in item._records),
                    acknowledged_capture_count=sum(len(item._records) for item in self._attempts),
                    orphan_count=self._orphans,
                    failed_attempts=[item["attempt_id"] for item in terminal if item["status"] == "FAILED"],
                    cancelled_attempts=[item["attempt_id"] for item in terminal if item["status"] == "CANCELLED"],
                    unsealed_attempts=[item.attempt_id for item in self._attempts if not item._terminal_written],
                    archives=[dict(attempt_id=item.attempt_id, archive_id=item._archive_id)
                              for item in self._attempts if item._archive_id is not None],
                    artifact_verified=False, evidence_incomplete=True,
                    returned_capture_only=True, preparse_failure_bodies_preserved=False,
                    budget_scope="runtime_partial_raw_journal", market_feed_complete=False,
                    execution_verified=False, performance_evidence=False)

    async def close(self):
        self._check_loop()
        if self._close_task is None:
            self._closing_requested = True
            self._close_task = asyncio.create_task(self._finish_close())
        return _copy(await _drain(self._close_task))

    async def _finish_close(self):
        # All admitted operations already own their lock wait, including a
        # publish whose caller has been cancelled. Do not cancel these tasks.
        tasks = tuple(self._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        async with self._lock:
            return await asyncio.to_thread(self._seal_close)

    def _seal_close(self):
        verified = False
        try:
            for item in self._attempts:
                if item._terminal is None:
                    try:
                        item._finish("CANCELLED", "SHUTDOWN", "OWNER_CLOSED")
                    except Exception:
                        self._latch("FAILED", "TERMINAL_WRITE_FAILED")
            self._check_path()
            self._orphans = self._orphan_count()
            seal = dict(schema_version=1, version=VERSION, protocol_sha256=fs._hash(self._protocol_raw),
                        closed_at=_time(utcnow()).isoformat(),
                        status=self._status if self._status != "OPEN" else "COMPLETE",
                        reason=self._reason, orphan_count=self._orphans,
                        attempts=[dict(attempt_id=item.attempt_id,
                                       request_sha256=fs._hash(item._request_raw),
                                       result_sha256=fs._hash(item._terminal_raw) if item._terminal_written else None)
                                  for item in self._attempts])
            seal_raw = _bytes(seal, SEAL_RESERVE)
            fs._write(self._directory, "seal.json", seal_raw)
            os.fsync(self._directory)
            self._meta_used += len(seal_raw)
            self._verify(seal_raw)
            verified = True
        except Exception:
            self._latch("FAILED", "FINAL_VERIFICATION_FAILED")
        finally:
            try:
                self._stack.close()
            except Exception:
                verified = False
                self._latch("FAILED", "DIRECTORY_CHANGED")
        self._closed = True
        result = self.summary()
        incomplete = (not verified or not self._attempts or self._status != "OPEN"
                      or bool(result["failed_attempts"] or result["cancelled_attempts"] or result["unsealed_attempts"])
                      or any(not item._records or False in item._report_flags.values()
                             for item in self._attempts))
        result.update(status=self._status if self._status != "OPEN" else "COMPLETE",
                      reason=self._reason, artifact_verified=verified,
                      evidence_incomplete=True if incomplete else None)
        self._summary = result
        return result

    def _orphan_count(self):
        count = 0
        for item in self._attempts:
            with item._directory() as fd:
                with fs._subdirectory(fd, "captures") as captures:
                    expected = {f'{record["sequence"]:06d}' + suffix
                                for record, _ in item._records
                                for suffix in (".body", ".receipt.json", ".record.json")}
                    count += len(set(os.listdir(captures)) - expected)
        return count

    def _verify(self, seal_raw):
        self._check_path()
        if (fs._read(self._directory, "protocol.json", MAX_REQUEST) != self._protocol_raw
                or fs._read(self._directory, "seal.json", SEAL_RESERVE) != seal_raw
                or set(os.listdir(self._directory)) != {"protocol.json", "attempts", "seal.json"}
                or set(os.listdir(self._attempt_fd)) != {item.attempt_id for item in self._attempts}
                or _verify_boot(self._profile, self._boot_directory, self._binding) != self._boot_raw):
            _fail("FINAL_VERIFICATION_FAILED")
        for item in self._attempts:
            with item._directory() as fd:
                if (set(os.listdir(fd)) != {"request.json", "captures", "result.json"}
                        or fs._read(fd, "request.json", MAX_REQUEST) != item._request_raw
                        or not item._terminal_written
                        or fs._read(fd, "result.json", MAX_RESULT) != item._terminal_raw):
                    _fail("FINAL_VERIFICATION_FAILED")
                with fs._subdirectory(fd, "captures") as captures:
                    expected = set()
                    for record, descriptor_raw in item._records:
                        prefix = f'{record["sequence"]:06d}'
                        names = [prefix + suffix for suffix in (".body", ".receipt.json", ".record.json")]
                        expected.update(names)
                        raw = fs._read(captures, names[0], MAX_BODY)
                        receipt = fs._read(captures, names[1], MAX_RECEIPT)
                        if (len(raw) != record["body_size"] or fs._hash(raw) != record["body_sha256"]
                                or len(receipt) != record["receipt_size"]
                                or fs._hash(receipt) != record["receipt_sha256"]
                                or fs._read(captures, names[2], MAX_RECORD) != descriptor_raw):
                            _fail("FINAL_VERIFICATION_FAILED")
                    if set(os.listdir(captures)) != expected:
                        _fail("FINAL_VERIFICATION_FAILED")


class Attempt:
    def __init__(self, owner, number, kind, raw, metadata, count):
        self._owner = owner
        self.attempt_id = f"{number:06d}-{kind}"
        self._kind = kind
        self._remaining_raw, self._remaining_meta, self._remaining_count = raw, metadata, count
        self._records = []
        self._terminal = self._terminal_raw = self._archive_id = None
        self._terminal_written = False
        self._report_flags = {}
        self._request_raw = b"{}"
        self._inode = None

    def _directory(self):
        stack = ExitStack()
        try:
            self._owner._check_path()
            fd = stack.enter_context(fs._subdirectory(self._owner._attempt_fd, self.attempt_id))
            if self._inode != (os.fstat(fd).st_dev, os.fstat(fd).st_ino):
                self._owner._latch("FAILED", "DIRECTORY_CHANGED")
                _fail("DIRECTORY_CHANGED")
            # Let callers use this context manager without retaining more FDs.
            return _AttemptDirectory(stack, fd)
        except Exception:
            stack.close()
            raise

    async def candle(self, capture):
        if self._kind != "prefix":
            _fail("CAPTURE_KIND_INVALID")
        if type(capture) is not dict or set(capture) != {"schema_version", "request", "response", "raw"}:
            _fail("CAPTURE_INVALID")
        receipt = {key: value for key, value in capture.items() if key != "raw"}
        await self._capture(capture["raw"], receipt, "toss", len(self._records) + 1, MAX_BODY)

    async def action(self, capture):
        if self._kind != "actions":
            _fail("CAPTURE_KIND_INVALID")
        if type(capture) is not dict or set(capture) != {"source", "page", "raw", "receipt"}:
            _fail("CAPTURE_INVALID")
        source, page = capture["source"], capture["page"]
        if (type(source) is not str or source not in {"nyse", "nyse_recheck", "yahoo", "issuer"}
                or (source in {"nyse", "nyse_recheck"}
                    and (type(page) is not int or not 1 <= page <= 50))
                or (source in {"yahoo", "issuer"} and page is not None)):
            _fail("CAPTURE_INVALID")
        await self._capture(capture["raw"], capture["receipt"], source, page, MAX_ACTION_BODY)

    async def _capture(self, raw, receipt, role, page, limit):
        if type(raw) is not bytes or not 0 < len(raw) <= limit or type(receipt) is not dict:
            _fail("CAPTURE_SIZE")
        receipt_raw = _bytes(receipt, MAX_RECEIPT)  # Freeze before lock wait/cancellation.
        await self._owner._owned(self._save, raw, receipt_raw, role, page)

    def _save(self, raw, receipt_raw, role, page):
        if self._terminal is not None:
            _fail("ATTEMPT_TERMINAL")
        sequence = len(self._records) + 1
        record = dict(schema_version=1, sequence=sequence, source=role, page=page,
                      body_size=len(raw), body_sha256=fs._hash(raw),
                      receipt_size=len(receipt_raw), receipt_sha256=fs._hash(receipt_raw))
        descriptor_raw = _bytes(record, MAX_RECORD)
        self._owner._charge(self, raw=len(raw), meta=len(receipt_raw) + len(descriptor_raw), captures=1)
        with self._directory() as fd:
            with fs._subdirectory(fd, "captures") as captures:
                prefix = f"{sequence:06d}"
                fs._write(captures, prefix + ".body", raw)
                fs._write(captures, prefix + ".receipt.json", receipt_raw)
                fs._write(captures, prefix + ".record.json", descriptor_raw)
                os.fsync(captures)
        self._records.append((record, descriptor_raw))  # ACK only after all fsyncs.

    async def publish(self, publisher, /, *args, **kwargs):
        if (not callable(publisher) or inspect.iscoroutinefunction(publisher)
                or inspect.isasyncgenfunction(publisher)):
            _fail("PUBLISHER_INVALID")
        return await self._owner._owned(self._publish, publisher, args, kwargs)

    def _publish(self, publisher, args, kwargs):
        if self._terminal is not None:
            _fail("ATTEMPT_TERMINAL")
        try:
            result = publisher(*args, **kwargs)
        except Exception:
            # Semantic publisher rejection is not a permanent journal failure.
            # The producer records its fixed stage; captured raw stays readable.
            _fail("PUBLISH_FAILED")
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            _fail("PUBLISHER_INVALID")
        self._archive_id = _digest(result.archive_id)
        report = result.report()
        report_raw = _bytes(report, fs.MAX_REPORT)
        if type(report) is not dict:
            _fail("PUBLISHER_INVALID")
        self._report_flags = {key: report[key] for key in ("complete", "usable_for_paper_context")
                              if type(report.get(key)) is bool}
        self._finish("ARCHIVED", "PUBLISH", "ARCHIVE_PUBLISHED", report_sha256=fs._hash(report_raw))
        return result

    async def fail(self, *, status="FAILED", stage, code):
        if (type(status) is not str or status not in {"FAILED", "CANCELLED"}
                or type(stage) is not str or stage not in STAGES
                or type(code) is not str or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) is None):
            _fail("TERMINAL_INVALID")
        # Closing owns terminal completion once admission is shut. A prior
        # ARCHIVED result wins over the caller's subsequent cancellation.
        if self._terminal is not None:
            return
        return await self._owner._owned(self._finish, status, stage, code)

    def _finish(self, status, stage, code, *, report_sha256=None):
        if self._terminal is not None:
            return
        terminal = dict(schema_version=1, attempt_id=self.attempt_id, status=status, stage=stage, code=code,
                        ended_at=_time(utcnow()).isoformat(), archive_id=self._archive_id,
                        report_sha256=report_sha256, archive_report_flags=self._report_flags,
                        captures=[record for record, _ in self._records],
                        returned_capture_only=True, consumer_used=None, consumer_use_verified=False,
                        market_feed_complete=False, execution_verified=False)
        terminal_raw = _bytes(terminal, MAX_RESULT)
        self._terminal, self._terminal_raw = terminal, terminal_raw
        self._owner._charge(self, meta=len(terminal_raw))
        try:
            with self._directory() as fd:
                fs._write(fd, "result.json", terminal_raw)
                os.fsync(fd)
            self._terminal_written = True
        finally:
            self._owner._release(self)


class _AttemptDirectory:
    def __init__(self, stack, fd):
        self._stack, self._fd = stack, fd

    def __enter__(self):
        return self._fd

    def __exit__(self, *args):
        return self._stack.__exit__(*args)
