"""Immutable, receipt-dated public market data for prospective research.

This module never imports broker credentials or submits orders. Yahoo snapshots
can revise historical bars; retaining each raw response lets a study bind the
exact revision that was available at a particular UTC receipt time.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import socket
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SYMBOLS = ("SOXL", "TQQQ")
INTERVALS = ("5m", "1d")
LOCK_PORT = 18973
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "data" / "research-forward"


class ArchiveError(ValueError):
    """The archive cannot safely accept or read this snapshot."""


class ArchiveClockError(ArchiveError):
    """Receipt time is duplicated or precedes the most recent manifest entry."""


def utc_time(value: datetime | str | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ArchiveError("Receipt timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def _iso(value: datetime | str | None) -> str:
    return utc_time(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _allowed(symbol: str, interval: str) -> None:
    if symbol not in SYMBOLS or interval not in INTERVALS:
        raise ArchiveError("Only SOXL/TQQQ and 5m/1d public data are permitted")


def request_url(symbol: str, interval: str) -> str:
    _allowed(symbol, interval)
    query = urlencode({"range": "60d" if interval == "5m" else "2y", "interval": interval,
                       "includePrePost": "false", "events": "div,splits"})
    return f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{query}"


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def validate_payload(raw: bytes, symbol: str, interval: str) -> dict:
    """Check response identity/shape only; strategy code owns bar parsing."""
    _allowed(symbol, interval)
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_RESPONSE_BYTES:
        raise ArchiveError("Invalid public response size")
    try:
        payload = json.loads(raw)
        chart = payload["chart"]
        if not isinstance(chart, dict):
            raise ArchiveError("Malformed chart envelope")
        if chart.get("error"):
            raise ArchiveError("Provider returned an error response")
        results = chart["result"]
        if len(results) != 1:
            raise ArchiveError("Expected one public instrument")
        result = results[0]
        if result["meta"]["symbol"] != symbol:
            raise ArchiveError("Public response symbol mismatch")
        granularity = result["meta"].get("dataGranularity")
        if granularity is not None and granularity != interval:
            raise ArchiveError("Public response interval mismatch")
        stamps = result["timestamp"]
        if not isinstance(stamps, list) or not stamps:
            raise ArchiveError("Public response has no timestamps")
        if any(isinstance(t, bool) or not isinstance(t, int) or t <= 0 for t in stamps):
            raise ArchiveError("Invalid timestamp structure")
        quote = result["indicators"]["quote"][0]
        if any(not isinstance(quote.get(k), list) or len(quote[k]) != len(stamps)
               for k in ("open", "high", "low", "close", "volume")):
            raise ArchiveError("Public quote lengths do not match timestamps")
        if not any(all(isinstance(quote[k][i], (int, float)) and not isinstance(quote[k][i], bool)
                       and math.isfinite(quote[k][i]) for k in ("open", "high", "low", "close", "volume"))
                   for i in range(len(stamps))):
            raise ArchiveError("Public response has no complete numeric quotes")
    except (KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ArchiveError("Malformed public market data response") from exc
    return payload


@contextmanager
def _process_lock():
    # A kernel-owned lock disappears on process exit; no stale lock-file removal.
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            lock.bind(("127.0.0.1", LOCK_PORT))
        except OSError as exc:
            raise ArchiveError("Another archive writer holds process lock 18973") from exc
        yield
    finally:
        lock.close()


def _atomic_write(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".archive-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        Path(temp_name).unlink(missing_ok=True)


def read_manifest(root: Path | str = DEFAULT_ROOT) -> list[dict]:
    path = Path(root) / "manifest.jsonl"
    if not path.exists():
        return []
    raw = path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise ArchiveError("Manifest contains an incomplete record")
    rows = []
    previous = None
    try:
        for line in raw.splitlines():
            row = json.loads(line)
            receipt = utc_time(row["received_at"])
            if previous is not None and receipt <= previous:
                raise ArchiveClockError("Manifest receipt times are not strictly increasing")
            previous = receipt
            _allowed(row["symbol"], row["interval"])
            if row["status"] not in ("ok", "error") or row["provider"] != "Yahoo":
                raise ArchiveError("Invalid archive manifest record")
            rows.append(row)
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ArchiveError("Invalid archive manifest") from exc
    return rows


def _append_locked(root: Path, row: dict, raw: bytes | None = None) -> dict:
    history = read_manifest(root)
    if history and utc_time(row["received_at"]) <= utc_time(history[-1]["received_at"]):
        raise ArchiveClockError("New receipt must be later than every stored receipt")
    if raw is not None:
        path = root / row["path"]
        if path.exists():
            if sha256(path.read_bytes()) != row["data_sha256"]:
                raise ArchiveError("Existing immutable raw snapshot failed integrity check")
        else:
            _atomic_write(path, raw)
    manifest = root / "manifest.jsonl"
    prior = manifest.read_bytes() if manifest.exists() else b""
    # Append-only logical history, atomic replacement: readers never see a half line.
    addition = (json.dumps(row, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write(manifest, prior + addition)
    return row


def _record(symbol: str, interval: str, received_at: datetime | str | None) -> dict:
    return {"schema_version": 1, "provider": "Yahoo", "symbol": symbol, "interval": interval,
            "received_at": _iso(received_at), "request_sha256": sha256(request_url(symbol, interval).encode())}


def archive_snapshot(root: Path | str, symbol: str, interval: str, raw: bytes,
                     received_at: datetime | str | None = None) -> dict:
    payload = validate_payload(raw, symbol, interval)
    stamps = payload["chart"]["result"][0]["timestamp"]
    digest = sha256(raw)
    row = _record(symbol, interval, received_at)
    row.update(status="ok", data_sha256=digest, path=f"raw/{digest}.json", timestamp_count=len(stamps),
               first_timestamp=min(stamps), last_timestamp=max(stamps))
    with _process_lock():
        return _append_locked(Path(root), row, raw)


def sanitized_error(error: Exception) -> str:
    """Only fixed categories/status codes are persisted; never exception text."""
    if isinstance(error, HTTPError):
        return f"http_{error.code}" if isinstance(error.code, int) else "http_error"
    if isinstance(error, (TimeoutError, socket.timeout)):
        return "request_timeout"
    if isinstance(error, URLError):
        return "network_error"
    if isinstance(error, ArchiveError):
        return "invalid_provider_payload"
    return "request_failed"


def archive_failure(root: Path | str, symbol: str, interval: str, error: Exception,
                    received_at: datetime | str | None = None) -> dict:
    row = _record(symbol, interval, received_at)
    row.update(status="error", error_code=sanitized_error(error))
    with _process_lock():
        return _append_locked(Path(root), row)


def latest_snapshot(root: Path | str, symbol: str, interval: str,
                    as_of: datetime | str | None = None) -> dict | None:
    _allowed(symbol, interval)
    cutoff = utc_time(as_of) if as_of is not None else None
    for row in reversed(read_manifest(root)):
        if (row["status"] == "ok" and row["symbol"] == symbol and row["interval"] == interval
                and (cutoff is None or utc_time(row["received_at"]) <= cutoff)):
            return row
    return None


def load_snapshot(root: Path | str, record: dict) -> dict:
    if record.get("status") != "ok":
        raise ArchiveError("Cannot load a failed collection")
    digest = record.get("data_sha256", "")
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ArchiveError("Invalid snapshot digest")
    expected_path = f"raw/{digest}.json"
    if record.get("path") != expected_path:
        raise ArchiveError("Snapshot path must match its content address")
    raw = (Path(root) / expected_path).read_bytes()
    if sha256(raw) != digest:
        raise ArchiveError("Snapshot failed SHA256 verification")
    return validate_payload(raw, record["symbol"], record["interval"])


def fetch_public(symbol: str, interval: str) -> bytes:
    request = Request(request_url(symbol, interval), headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=30) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    validate_payload(raw, symbol, interval)
    return raw


def collect_archive(root: Path | str = DEFAULT_ROOT) -> list[dict]:
    records = []
    for symbol in SYMBOLS:
        for interval in INTERVALS:
            try:
                raw = fetch_public(symbol, interval)
            except Exception as exc:
                records.append(archive_failure(root, symbol, interval, exc))
                continue
            # Storage, integrity or clock failures must abort, not become fake network errors.
            records.append(archive_snapshot(root, symbol, interval, raw))
    return records


def archive_status(root: Path | str = DEFAULT_ROOT) -> dict:
    rows = read_manifest(root)
    pairs = []
    for symbol in SYMBOLS:
        for interval in INTERVALS:
            matching = [r for r in rows if r["symbol"] == symbol and r["interval"] == interval]
            successful = [r for r in matching if r["status"] == "ok"]
            last = successful[-1] if successful else None
            pairs.append({"symbol": symbol, "interval": interval,
                          "latest_attempt": matching[-1] if matching else None,
                          "latest_success": last, "successful_receipts": len(successful),
                          "unique_revisions": len({r["data_sha256"] for r in successful})})
    return {"provider": "Yahoo", "root": str(Path(root).resolve()), "records": len(rows), "pairs": pairs,
            "note": "Receipt time establishes availability; current-session bars may be incomplete."}
