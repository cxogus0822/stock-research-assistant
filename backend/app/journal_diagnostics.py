"""Pure diagnostics of one fixed normalized callback-arrival prefix.

A hash-valid prefix is not a terminally verified journal. These functions do not
read files, verify code copies, simulate fills, or infer missed exchange events.
Receipt-minus-exchange ages include coarse exchange timestamps and callback
scheduling; they are not measurements of network latency.
"""

from __future__ import annotations

import json
import math
import re
from collections import deque
from zoneinfo import ZoneInfo

from backend.app.market_journal import (
    MAX_CODE_BYTES,
    MAX_DEPTH,
    MAX_METADATA_BYTES,
    MAX_ROW_BYTES,
    REJECTIONS,
    SEAL_RESERVE,
    STATUSES,
    VERSION,
    _code_name,
    _encoded,
    _hash,
    _symbols,
    _utc,
    sanitize_message,
)

MAX_PREFIX_BYTES = 128 * 1024 * 1024
MAX_QUOTE_AGE_SECONDS = 2.0
DEDUP_WINDOW = 2000
NY = ZoneInfo("America/New_York")


class JournalDiagnosticsError(RuntimeError):
    """Fixed public error code with no input or exception text."""


def _finite(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1e12:
        raise ValueError
    return value


def _digest(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _json_line(raw):
    value = json.loads(raw)
    # Writer output is canonical. This also rejects duplicate JSON keys, NaN,
    # extra trailing objects, and noncanonical timestamp/numeric payloads below.
    if type(value) is not dict or _encoded(value) + b"\n" != raw:
        raise ValueError
    return value


def _protocol(raw):
    if type(raw) is not bytes or not raw or len(raw) > MAX_METADATA_BYTES:
        raise ValueError
    p = _json_line(raw)
    keys = {"version", "started_at", "deadline", "monotonic_start", "duration_seconds",
            "symbols", "max_bytes", "max_row_bytes", "max_depth", "capture_kind",
            "market_feed_complete", "execution_verified", "code_files"}
    if set(p) != keys:
        raise ValueError
    if (
        type(p["version"]) is not int or p["version"] != VERSION
        or p["market_feed_complete"] is not False or p["execution_verified"] is not False
        or p["capture_kind"] != "NORMALIZED_CALLBACK_ARRIVALS"
        or type(p["symbols"]) is not list or list(_symbols(p["symbols"])) != p["symbols"]
        or type(p["max_bytes"]) is not int or not 32768 <= p["max_bytes"] <= MAX_PREFIX_BYTES
        or type(p["max_row_bytes"]) is not int or p["max_row_bytes"] != MAX_ROW_BYTES
        or type(p["max_depth"]) is not int or p["max_depth"] != MAX_DEPTH
        or not 0 < _finite(p["duration_seconds"]) <= 86400
        or type(p["code_files"]) is not list or not 1 <= len(p["code_files"]) <= 32
    ):
        raise ValueError
    started, deadline = _utc(p["started_at"]), _utc(p["deadline"])
    _finite(p["monotonic_start"])
    if p["started_at"] != started.isoformat() or p["deadline"] != deadline.isoformat():
        raise ValueError
    if (deadline - started).total_seconds() != p["duration_seconds"]:
        raise ValueError
    names, code_bytes = set(), 0
    for code in p["code_files"]:
        if (
            type(code) is not dict or set(code) != {"path", "bytes", "sha256"}
            or type(code["path"]) is not str or not code["path"].startswith("code/")
            or type(code["bytes"]) is not int or not 0 <= code["bytes"] <= MAX_CODE_BYTES
            or not _digest(code["sha256"])
        ):
            raise ValueError
        name = "code/" + _code_name(code["path"][5:])
        if name != code["path"] or name in names:
            raise ValueError
        names.add(name)
        code_bytes += code["bytes"]
    if len(raw) + code_bytes + SEAL_RESERVE > p["max_bytes"]:
        raise ValueError
    return p, code_bytes


def validate_prefix(protocol_raw: bytes, events_raw: bytes):
    """Return owned rows for a complete-line prefix; a partial tail is an error.

    PREFIX_ONLY never verifies a terminal seal or referenced code-file contents.
    The caller must freeze the exact byte inputs before invoking this function.
    """
    try:
        protocol, code_bytes = _protocol(protocol_raw)
    except Exception:
        raise JournalDiagnosticsError("DIAGNOSTICS_PROTOCOL_INVALID") from None
    if type(events_raw) is not bytes or len(events_raw) > MAX_PREFIX_BYTES:
        raise JournalDiagnosticsError("DIAGNOSTICS_PREFIX_INVALID")
    if events_raw and not events_raw.endswith(b"\n"):
        raise JournalDiagnosticsError("DIAGNOSTICS_PREFIX_PARTIAL_ROW")
    try:
        if len(protocol_raw) + code_bytes + len(events_raw) + SEAL_RESERVE > protocol["max_bytes"]:
            raise ValueError
        last_hash = _hash(protocol_raw)
        last_at = _utc(protocol["started_at"])
        last_mono = protocol["monotonic_start"]
        deadline = _utc(protocol["deadline"])
        mono_deadline = last_mono + protocol["duration_seconds"]
        rows = []
        for raw in events_raw.splitlines(keepends=True):
            if len(raw) > MAX_ROW_BYTES:
                raise ValueError
            row = _json_line(raw)
            base = {"seq", "received_at", "monotonic_seconds", "prev_hash", "hash", "kind"}
            kind = row.get("kind")
            extra = {"message"} if kind == "message" else {"status"} if kind == "status" else {"code"} if kind == "rejected" else set()
            if not extra or set(row) != base | extra or type(row["seq"]) is not int or row["seq"] != len(rows) + 1:
                raise ValueError
            if not _digest(row["hash"]) or row["prev_hash"] != last_hash:
                raise ValueError
            if row["hash"] != _hash(_encoded({k: v for k, v in row.items() if k != "hash"})):
                raise ValueError
            at, mono = _utc(row["received_at"]), _finite(row["monotonic_seconds"])
            if row["received_at"] != at.isoformat() or not last_at <= at < deadline or not last_mono <= mono < mono_deadline:
                raise ValueError
            if kind == "message":
                safe = sanitize_message(row["message"], protocol["symbols"])
                if safe is None or "journal_rejection" in safe or safe != row["message"]:
                    raise ValueError
                if _encoded(safe) != _encoded(row["message"]) or _utc(safe["data"]["timestamp"]) > at:
                    raise ValueError
            elif kind == "status":
                if type(row["status"]) is not str or row["status"] not in STATUSES:
                    raise ValueError
            elif type(row["code"]) is not str or row["code"] not in REJECTIONS:
                raise ValueError
            rows.append(row)
            last_hash, last_at, last_mono = row["hash"], at, mono
        return {
            "status": "PREFIX_ONLY", "protocol": protocol, "rows": rows, "events": len(rows),
            "protocol_sha256": _hash(protocol_raw), "events_sha256": _hash(events_raw),
            "prefix_bytes": len(events_raw), "last_hash": last_hash,
            "first_received_at": rows[0]["received_at"] if rows else None,
            "last_received_at": rows[-1]["received_at"] if rows else None,
            "terminal_seal_verified": False, "code_snapshots_verified": False,
            "market_feed_complete": False, "execution_verified": False,
        }
    except Exception:
        raise JournalDiagnosticsError("DIAGNOSTICS_PREFIX_INVALID") from None


def _ages(values):
    if not values:
        return dict(count=0, min=None, p50=None, p95=None, max=None, mean=None)
    values = sorted(values)
    return {"count": len(values), "min": values[0], "max": values[-1],
            "p50": values[math.ceil(len(values) * .50) - 1],
            "p95": values[math.ceil(len(values) * .95) - 1],
            "mean": round(math.fsum(values) / len(values), 6)}


def analyze_prefix(protocol_raw: bytes, events_raw: bytes, *, max_quote_age_seconds=MAX_QUOTE_AGE_SECONDS):
    """Conservative frame/quote diagnostics, never engine acceptance or P&L.

    Exact (exchange time, price, volume) suppression uses 2,000 recent frames per
    symbol and NY trading date, resetting on disconnect/reconnect. No trade ID
    exists, so identical genuine prints can be suppressed. Distinct frames at
    the same exchange time retain recorded arrival order. Trade/book exchange
    watermarks never move backward. Every symbol-less rejected row invalidates
    all cached books; it does not identify which symbol actually had bad data.

    Eligibility requires a preceding book and quote age <=2 seconds relative to
    BOTH trade exchange time and trade callback receipt time. It is only quote
    evidence: market hours, connection/reconciliation, quarantine, fees, position,
    strategy state and engine processing delays are not reconstructed here.
    """
    if type(max_quote_age_seconds) not in (int, float) or not math.isfinite(max_quote_age_seconds) or not 0 < max_quote_age_seconds <= MAX_QUOTE_AGE_SECONDS:
        raise JournalDiagnosticsError("DIAGNOSTICS_QUOTE_WINDOW_INVALID")
    prefix = validate_prefix(protocol_raw, events_raw)
    symbols = prefix["protocol"]["symbols"]
    stats, state = {}, {}
    for symbol in symbols:
        stats[symbol] = {
            "available": False, "trade_arrivals": 0, "book_arrivals": 0,
            "candidate_trade_frames": 0, "exact_duplicate_trade_frames": 0, "older_trade_frames": 0,
            "older_book_frames": 0,
            "quote_checks": {k: 0 for k in ("eligible", "absent", "future_exchange", "stale_exchange", "stale_receipt")},
            "trade_age_seconds": [], "book_age_seconds": [],
        }
        state[symbol] = {"book": None, "book_time": None, "trade_time": None,
                         "seen": deque(maxlen=DEDUP_WINDOW), "seen_set": set(), "day": None}
    reset_counts = {"DISCONNECTED": 0, "RECONNECTING": 0, "REJECTED_SYMBOL_UNKNOWN": 0}
    status_counts = dict.fromkeys(sorted(STATUSES), 0)
    rejection_counts = dict.fromkeys(sorted(REJECTIONS), 0)
    for row in prefix["rows"]:
        kind = row["kind"]
        if kind != "message":
            if kind == "rejected":
                rejection_counts[row["code"]] += 1
                reset_counts["REJECTED_SYMBOL_UNKNOWN"] += 1
                for s in state.values():
                    s["book"] = None
            else:
                status_counts[row["status"]] += 1
                if row["status"] != "CONNECTED":
                    reset_counts[row["status"]] += 1
                    for s in state.values():
                        s["book"] = None
                        s["seen"].clear()
                        s["seen_set"].clear()
                        s["day"] = None
            continue
        message = row["message"]
        category, _, symbol = message["topic"].split(":")
        data, at = message["data"], _utc(row["received_at"])
        t = _utc(data["timestamp"])
        item, s = stats[symbol], state[symbol]
        item["available"] = True
        if category == "orderbook":
            item["book_arrivals"] += 1
            item["book_age_seconds"].append((at - t).total_seconds())
            if s["book_time"] is not None and t < s["book_time"]:
                item["older_book_frames"] += 1
                s["book"] = None
            else:
                s["book"], s["book_time"] = (t, at), t
            continue
        item["trade_arrivals"] += 1
        item["trade_age_seconds"].append((at - t).total_seconds())
        if s["trade_time"] is not None and t < s["trade_time"]:
            item["older_trade_frames"] += 1
            continue
        day = t.astimezone(NY).date()
        if s["day"] != day:
            s["seen"].clear()
            s["seen_set"].clear()
            s["day"] = day
        key = (t, data["price"], data["volume"])
        if key in s["seen_set"]:
            item["exact_duplicate_trade_frames"] += 1
            continue
        if len(s["seen"]) == DEDUP_WINDOW:
            s["seen_set"].discard(s["seen"][0])
        s["seen"].append(key)
        s["seen_set"].add(key)
        s["trade_time"] = t
        item["candidate_trade_frames"] += 1
        book = s["book"]
        if book is None:
            reason = "absent"
        elif t < book[0]:
            reason = "future_exchange"
        elif (t - book[0]).total_seconds() > max_quote_age_seconds:
            reason = "stale_exchange"
        elif (at - book[0]).total_seconds() > max_quote_age_seconds or (at - book[1]).total_seconds() > max_quote_age_seconds:
            reason = "stale_receipt"
        else:
            reason = "eligible"
        item["quote_checks"][reason] += 1
    for item in stats.values():
        for key in ("trade_age_seconds", "book_age_seconds"):
            item[key] = _ages(item[key])
    return {
        **{k: v for k, v in prefix.items() if k not in {"rows", "protocol"}},
        "symbols": stats, "status_counts": status_counts, "rejection_counts": rejection_counts,
        "book_resets": reset_counts, "quote_max_age_seconds": max_quote_age_seconds,
        "duplicate_window_frames": DEDUP_WINDOW, "age_quantile_method": "NEAREST_RANK",
        "age_measure": "CALLBACK_RECEIPT_MINUS_EXCHANGE_TIME_NOT_NETWORK_LATENCY",
        "frame_filter": "CONSERVATIVE_PER_SYMBOL_EXACT_FRAME_SUPPRESSION_NO_TRADE_ID",
        "quote_checks_are_execution_eligibility": False,
        "missing_exchange_messages_inferred": False,
    }
