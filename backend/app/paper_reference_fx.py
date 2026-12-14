"""A dated USD/KRW display-rate observation for initial PAPER capital only.

The provider's display ``rate`` is selected explicitly, not its ``midRate``.
Neither is an executable conversion quote. Bodies returned by coordinated HTTP
are saved before semantic parsing; HTTP buffers before our 64 KiB parser limit.
There is no fallback authentication, account read, conversion, or client close.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from backend.app.domain import utcnow
from backend.app.paper_broker_transport import validate_borrowed_paper_client
from backend.app.paper_profile import reference_capital
from backend.app.research_runs import ResearchRun, digest

VERSION = "paper-reference-fx-v1"
MAX_BODY = 64 * 1024
PATH = "/api/v1/exchange-rate"
QUERY = {"baseCurrency": "USD", "quoteCurrency": "KRW"}
URL = "https://openapi.tossinvest.com" + PATH + "?baseCurrency=USD&quoteCurrency=KRW"
ROOT = Path(__file__).resolve().parents[2]
SOURCES = (
    "backend/app/paper_reference_fx.py", "backend/app/paper_profile.py",
    "backend/app/paper_broker_transport.py", "backend/app/research_runs.py",
    "backend/app/toss.py", "backend/app/broker_http.py", "backend/app/broker_coordination.py",
    "backend/app/broker_runtime.py", "backend/app/config.py", "backend/app/domain.py",
    "requirements-lock.txt",
)
PROTOCOL = dict(schema_version=1, version=VERSION, endpoint=PATH,
    spec_version="1.2.24", spec_sha256="7e753c21dc4b938d8f9610ce3efd6542783018977cb030e39db5a006f5b59d40",
    selected_field="rate", unit="KRW_PER_USD", reference_krw="1000000",
    reference_kind="DATED_PROVIDER_DISPLAY_RATE", actual_conversion=False,
    performance_evidence=False, returned_response_only=True, parser_body_limit=MAX_BODY,
    limit_applied_after_http_buffering=True)
SELECTION = dict(method="GET", url=URL, query=QUERY, historical_query=False,
                 implicit_latest_selection=False, promotion_allowed=False)


class PaperReferenceFXError(ValueError):
    """Fixed public codes; never response bodies, credentials or raw exceptions."""


def _fail(code):
    raise PaperReferenceFXError("PAPER_REFERENCE_FX_" + code)


def _time(value):
    try:
        if type(value) is str:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError
        return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        _fail("TIME_INVALID")


def _json(raw, limit=MAX_BODY):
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
        json.dumps(value, allow_nan=False)
        return value
    except (ValueError, UnicodeError, TypeError, OverflowError, RecursionError):
        _fail("JSON_INVALID")


def _decimal(value, *, positive=True):
    if (type(value) is not str or not 1 <= len(value) <= 30
            or not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", value)):
        _fail("DECIMAL_INVALID")
    result = Decimal(value)
    if not result.is_finite() or positive and result <= 0:
        _fail("DECIMAL_INVALID")
    return result


@contextmanager
def _private_writes():
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


def _check_directory(path):
    path = Path(os.path.abspath(path))
    for parent in reversed((path, *path.parents)):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode):
            _fail("DIRECTORY_INVALID")
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        _fail("DIRECTORY_NOT_PRIVATE")
    return path


def _safe_read(root, name, limit):
    relative = Path(name)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in name.split("/")):
        _fail("ARTIFACT_PATH_INVALID")
    path = root / relative
    for parent in reversed((path.parent, *path.parent.parents)):
        if parent == root or root in parent.parents:
            _check_directory(parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_mode & 0o077 or before.st_nlink != 1
                or not 0 < before.st_size <= limit):
            _fail("ARTIFACT_INVALID")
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
            _fail("ARTIFACT_CHANGED")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _request_guard(request):
    allowed = {"host", "accept", "accept-encoding", "connection", "user-agent", "authorization"}
    if (request.method != "GET" or str(request.url) != URL or request.content
            or set(request.headers) - allowed):
        _fail("REQUEST_INVALID")


def _receipt(response, started, ended, raw):
    # Never archive arbitrary headers or a potentially credential-bearing URL.
    actual = response.request
    try:
        received = _time(response.extensions.get("broker_received_at")).isoformat()
    except PaperReferenceFXError:
        received = None
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return dict(schema_version=1, requested_at=started.isoformat(), completed_at=ended.isoformat(),
        received_at=received, request_url=URL,
        actual_request_matches=actual.method == "GET" and str(actual.url) == URL,
        status=response.status_code, content_type="application/json" if content_type == "application/json" else None,
        redirects=len(response.history), body_sha256=digest(raw), body_bytes=len(raw))


def _derive(raw, receipt, run_path):
    expected = {"schema_version", "requested_at", "completed_at", "received_at", "request_url",
                "actual_request_matches", "status", "content_type", "redirects", "body_sha256", "body_bytes"}
    if (type(receipt) is not dict or set(receipt) != expected
            or type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
            or receipt["request_url"] != URL or receipt["actual_request_matches"] is not True
            or type(receipt["status"]) is not int or receipt["status"] != 200
            or receipt["content_type"] != "application/json"
            or type(receipt["redirects"]) is not int or receipt["redirects"] != 0
            or receipt["body_sha256"] != digest(raw)
            or type(receipt["body_bytes"]) is not int or receipt["body_bytes"] != len(raw)):
        _fail("RECEIPT_INVALID")
    started, received, ended = (_time(receipt[key]) for key in ("requested_at", "received_at", "completed_at"))
    if not started <= received <= ended:
        _fail("RECEIPT_TIME_INVALID")
    body = _json(raw)
    value = body.get("result") if type(body) is dict and "error" not in body else None
    required = {"baseCurrency", "quoteCurrency", "rate", "midRate", "basisPoint", "rateChangeType", "validFrom", "validUntil"}
    if type(value) is not dict or not required <= set(value):
        _fail("RESPONSE_INVALID")
    if value["baseCurrency"] != "USD" or value["quoteCurrency"] != "KRW":
        _fail("CURRENCY_INVALID")
    rate, mid = _decimal(value["rate"]), _decimal(value["midRate"])
    basis = _decimal(value["basisPoint"], positive=False)
    # The provider can round basis points; do not invent a consistency tolerance.
    if value["rateChangeType"] not in ("UP", "DOWN", "EQUAL"):
        _fail("DIRECTION_INVALID")
    valid_from, valid_until = _time(value["validFrom"]), _time(value["validUntil"])
    if not valid_from <= received < valid_until:
        _fail("PROVIDER_WINDOW_INVALID")
    _, usd = reference_capital(rate)
    return dict(schema_version=1, version=VERSION, reference_krw="1000000", reference_fx=str(rate),
        mid_rate=str(mid), basis_point=str(basis), selected_field="rate", unit="KRW_PER_USD",
        fx_as_of=received.isoformat(), fx_source="toss-display-rate:sha256:" + digest(raw) + ":" + str(run_path),
        initial_usd=str(usd), valid_from=valid_from.isoformat(), valid_until=valid_until.isoformat(),
        body_sha256=digest(raw), reference_kind="DATED_PROVIDER_DISPLAY_RATE",
        actual_conversion=False, performance_evidence=False, returned_response_only=True)


def _evaluated(result, as_of):
    cutoff = _time(as_of)
    if cutoff < _time(result["fx_as_of"]):
        _fail("FUTURE_OBSERVATION")
    return {**result, "evaluation_as_of": cutoff.isoformat(),
            "reference_is_current": _time(result["valid_from"]) <= cutoff < _time(result["valid_until"])}


async def collect_reference_fx(client, *, output):
    """Borrow an exact shared PAPER client; preserve every returned body first."""
    run = None
    try:
        validate_borrowed_paper_client(client, getattr(client, "c", None))
        _request_guard(client.http.build_request("GET", PATH, params=QUERY))
        with _private_writes():
            Path(output).mkdir(parents=True, exist_ok=True, mode=0o700)
            output = _check_directory(output)
            run = ResearchRun(output, inputs={}, code_files={name: ROOT / name for name in SOURCES})
            run.write_json("protocol.json", PROTOCOL)
            run.write_json("selection-lock.json", SELECTION)
        started = _time(utcnow())
        validate_borrowed_paper_client(client, client.c)
        def admission():
            validate_borrowed_paper_client(client, client.c)
            _request_guard(client.http.build_request("GET", PATH, params=QUERY))
            return True
        response = await client.http.get(PATH, params=QUERY, extensions={"broker_before_send": admission})
        ended = _time(utcnow())
        raw = response.content
        with _private_writes():
            run.write_bytes("capture.body", raw)
            receipt = _receipt(response, started, ended, raw)
            run.write_json("capture.receipt.json", receipt)
        result = _derive(raw, receipt, run.path)
        with _private_writes():
            run.write_json("result.json", result)
            run.commit()
        return run.path, _evaluated(result, ended)
    except (Exception, asyncio.CancelledError) as exc:
        if run is not None and not run.completed:
            with suppress(Exception), _private_writes():
                run.write_json("failure.json", dict(status="CANCELLED" if isinstance(exc, asyncio.CancelledError) else "FAILED",
                    reason=str(exc) if isinstance(exc, PaperReferenceFXError) else "PAPER_REFERENCE_FX_COLLECTION_FAILED",
                    returned_response_only=True, actual_conversion=False, performance_evidence=False))
        if isinstance(exc, (PaperReferenceFXError, asyncio.CancelledError)):
            raise
        _fail("COLLECTION_FAILED")


def load_reference_fx(run_path, *, as_of):
    """Verify one explicit run and rederive at its original provider receipt.

An expired display quote remains a historical initial-capital reference.
``reference_is_current`` reports validity at the caller's explicit cutoff.
"""
    try:
        path = _check_directory(run_path)
        manifest = _json(_safe_read(path, "manifest.json", 256 * 1024), 256 * 1024)
        expected_files = {"run.json", "protocol.json", "selection-lock.json", "capture.body",
                          "capture.receipt.json", "result.json", *("code/" + name for name in SOURCES)}
        if (type(manifest) is not dict or manifest.get("status") != "COMPLETE"
                or type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1
                or manifest.get("run_id") != path.name
                or manifest.get("inputs") != {} or set(manifest.get("files", {})) != expected_files
                or set(manifest.get("code", {})) != set(SOURCES)):
            _fail("MANIFEST_INVALID")
        artifacts = {}
        for name, record in manifest["files"].items():
            raw = _safe_read(path, name, 2 * 1024 * 1024 if name.startswith("code/") else MAX_BODY)
            if (type(record) is not dict or set(record) != {"path", "sha256", "bytes"}
                    or record["path"] != name or record["sha256"] != digest(raw)
                    or type(record["bytes"]) is not int or record["bytes"] != len(raw)):
                _fail("ARTIFACT_CHANGED")
            artifacts[name] = raw
        for name in SOURCES:
            if manifest["code"][name] != manifest["files"]["code/" + name]:
                _fail("CODE_MANIFEST_INVALID")
        if (_json(artifacts["protocol.json"]) != PROTOCOL
                or _json(artifacts["selection-lock.json"]) != SELECTION):
            _fail("PROTOCOL_INVALID")
        run = _json(artifacts["run.json"])
        if run != {"schema_version": 1, "run_id": path.name, "started_at": manifest["started_at"]}:
            _fail("RUN_INVALID")
        receipt = _json(artifacts["capture.receipt.json"])
        if not _time(manifest["started_at"]) <= _time(receipt["requested_at"]) <= _time(receipt["completed_at"]) <= _time(manifest["completed_at"]):
            _fail("RUN_TIME_INVALID")
        result = _derive(artifacts["capture.body"], receipt, path)
        if result != _json(artifacts["result.json"]):
            _fail("RESULT_CHANGED")
        return _evaluated(result, as_of)
    except PaperReferenceFXError:
        raise
    except Exception:
        _fail("ARCHIVE_INVALID")
