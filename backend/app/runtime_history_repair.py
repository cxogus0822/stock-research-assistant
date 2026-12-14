"""Pure, missing-only repair of a known regular-session minute prefix.

This module never fetches data, changes price validation state, replays signals,
rolls a portfolio day, or places an order. Call only for receipt-stamped bars
from the existing authenticated REST owner. A source string is not provenance.
"""

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Literal

from backend.app.domain import Bar, iso, timestamp
from backend.app.market import NY, session

VERSION = "missing-only-runtime-history-v1"
MAX_HISTORY = 900
MAX_RECEIPT_AGE_SECONDS = 120
MAX_NEIGHBOR_JUMP = 0.08


@dataclass(frozen=True)
class RepairPlan:
    status: Literal["BLOCKED", "INCOMPLETE", "REPAIRED", "NOOP"]
    reason: str
    inserted: tuple[Bar, ...]
    merged_history: tuple[Bar, ...]
    missing_times: tuple[str, ...]
    audit: dict


class _Invalid(ValueError):
    pass


def _utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise _Invalid("INVALID_REQUEST_TIME")
    return value.astimezone(timezone.utc)


def _time_or_none(value):
    try:
        return iso(_utc(value))
    except (ValueError, TypeError, OverflowError):
        return None


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    ).hexdigest()


def _row_payload(bar):
    return {**bar.dict(), "time": iso(timestamp(bar.time))}


def _rows_hash(rows):
    try:
        return _hash([_row_payload(b) for b in rows])
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _values(bar):
    # Provenance is validated separately; formatting or source labels do not
    # turn the same observed OHLCV into a price revision.
    return (bar.symbol, iso(timestamp(bar.time)), bar.open, bar.high, bar.low, bar.close, bar.volume)


def _check_row(bar, symbol, bounds, code):
    if not isinstance(bar, Bar) or bar.symbol != symbol or not isinstance(bar.source, str):
        raise _Invalid(code)
    values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
    if any(
        not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v <= 0
        for v in values
    ):
        raise _Invalid(code)
    try:
        bar.validate()
        end = timestamp(bar.time)
        if end.second or end.microsecond:
            raise _Invalid(code)
        day = end.astimezone(NY).date()
        if day not in bounds:
            schedule = session(end)
            if not schedule.get("start") or not schedule.get("end"):
                raise _Invalid(code)
            bounds[day] = (timestamp(schedule["start"]), timestamp(schedule["end"]))
        begin, finish = bounds[day]
        if not begin < end <= finish:
            raise _Invalid(code)
        return end
    except (TypeError, ValueError, OverflowError, AttributeError):
        raise _Invalid(code) from None


def plan_repair(
    history: Mapping[str, Sequence[Bar]],
    symbol: str,
    candidates: Sequence[Bar],
    *,
    cutoff: datetime,
    received_at: datetime,
    now: datetime,
    price_validation: Mapping[str, dict],
) -> RepairPlan:
    """Stage one valid batch atomically; BLOCKED always returns original history.

    INCOMPLETE can contain legitimate insertions but never authorizes entries.
    The caller must commit history, bar records and this audit transactionally,
    and wait for a new completed SOXL bar before evaluating the repaired input.
    Every candidate must already be in the explicit current-session request
    range; out-of-range material is rejected, not silently discarded here.
    """
    original = ()
    supplied = ()
    request_symbol = (
        symbol if isinstance(symbol, str) and re.fullmatch(r"[A-Z][A-Z0-9.]{0,14}", symbol) else None
    )
    audit = {
        "version": VERSION,
        "symbol": request_symbol,
        "cutoff": _time_or_none(cutoff),
        "received_at": _time_or_none(received_at),
        "evaluated_at": _time_or_none(now),
        "source": "TOSS_REST_REPAIR_SAME_VENDOR",
        "before_sha256": None,
        "candidate_sha256": None,
        "session_start": None,
        "session_end": None,
        "expected_minutes": None,
    }

    def result(status, reason, inserted=(), merged=None, missing=()):
        merged = original if merged is None else tuple(merged)
        details = {
            **audit,
            "status": status,
            "reason": reason,
            "before_count": len(original),
            "candidate_count": len(supplied),
            "inserted_count": len(inserted),
            "inserted_times": [b.time for b in inserted],
            "after_count": len(merged),
            "after_sha256": _rows_hash(merged),
            "missing_count": len(missing),
            "missing_times": list(missing),
        }
        details["audit_sha256"] = _hash(details)
        return RepairPlan(status, reason, tuple(inserted), tuple(merged), tuple(missing), details)

    try:
        if request_symbol is None or not isinstance(history, Mapping) or symbol not in history:
            raise _Invalid("UNKNOWN_SYMBOL")
        if not isinstance(history[symbol], Sequence) or isinstance(history[symbol], (str, bytes)):
            raise _Invalid("INVALID_EXISTING_HISTORY")
        original = tuple(history[symbol])
        audit["before_sha256"] = _rows_hash(original)
        if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)):
            raise _Invalid("INVALID_CANDIDATE_BATCH")
        supplied = tuple(candidates)
        audit["candidate_sha256"] = _rows_hash(supplied)
        cutoff, received_at, now = _utc(cutoff), _utc(received_at), _utc(now)
        if not 0 <= (now - received_at).total_seconds() <= MAX_RECEIPT_AGE_SECONDS:
            raise _Invalid("INVALID_OR_STALE_RECEIPT")
        if received_at < cutoff or cutoff > now:
            raise _Invalid("INVALID_CUTOFF")
        if cutoff.astimezone(NY).date() != now.astimezone(NY).date():
            raise _Invalid("SESSION_CHANGED")
        if cutoff.second or cutoff.microsecond:
            raise _Invalid("INVALID_CUTOFF")
        schedule = session(now)
        if not schedule.get("start") or not schedule.get("end"):
            raise _Invalid("NO_REGULAR_SESSION")
        begin, finish = timestamp(schedule["start"]), timestamp(schedule["end"])
        if not begin < cutoff <= finish:
            raise _Invalid("INVALID_CUTOFF")
        audit.update(
            session_start=iso(begin),
            session_end=iso(finish),
            expected_minutes=int((cutoff - begin).total_seconds() // 60),
        )
        if not isinstance(price_validation, Mapping):
            raise _Invalid("INVALID_PRICE_VALIDATION_STATE")
        guard = price_validation.get(symbol, {})
        if not isinstance(guard, Mapping) or guard.get("status") not in (
            None,
            "CLEARED",
            "RECOVERED",
            "QUARANTINED",
        ):
            raise _Invalid("INVALID_PRICE_VALIDATION_STATE")
        if guard.get("status") == "QUARANTINED":
            raise _Invalid("PRICE_JUMP_QUARANTINED")
        if not original:
            raise _Invalid("NO_KNOWN_CLOSED_BAR")
        bounds = {now.astimezone(NY).date(): (begin, finish)}
        existing = {}
        last = None
        for bar in original:
            end = _check_row(bar, symbol, bounds, "INVALID_EXISTING_HISTORY")
            if end > now or (last is not None and end <= last):
                raise _Invalid("INVALID_EXISTING_HISTORY")
            existing[end] = bar
            last = end
        if last.astimezone(NY).date() != now.astimezone(NY).date() or cutoff > last:
            raise _Invalid("NO_KNOWN_CLOSED_BAR")
        if cutoff not in existing:
            raise _Invalid("CUTOFF_NOT_IN_HISTORY")
        observed = {}
        for bar in supplied:
            end = _check_row(bar, symbol, bounds, "INVALID_CANDIDATE_BAR")
            if bar.source != "toss_rest":
                raise _Invalid("INVALID_CANDIDATE_SOURCE")
            if not begin < end <= cutoff:
                raise _Invalid("CANDIDATE_OUTSIDE_REQUEST")
            if end in observed and _values(observed[end]) != _values(bar):
                raise _Invalid("CANDLE_DUPLICATE_CONFLICT")
            observed[end] = replace(bar, time=iso(end))
        inserts = {}
        for end, bar in observed.items():
            if end in existing:
                if _values(existing[end]) != _values(bar):
                    raise _Invalid("HISTORY_REVISION_CONFLICT")
            else:
                inserts[end] = bar
        joined = sorted({**existing, **inserts}.items())
        for (previous_end, previous), (end, bar) in zip(joined, joined[1:]):
            if (
                (previous_end in inserts or end in inserts)
                and previous_end.astimezone(NY).date() == end.astimezone(NY).date()
                and abs(bar.close / previous.close - 1) > MAX_NEIGHBOR_JUMP
            ):
                raise _Invalid("HISTORY_PRICE_DISCONTINUITY")
        merged = tuple(bar for _, bar in joined[-MAX_HISTORY:])
        present = {timestamp(bar.time) for bar in merged}
        expected = (begin + timedelta(minutes=i) for i in range(1, audit["expected_minutes"] + 1))
        missing = tuple(iso(end) for end in expected if end not in present)
        inserted = tuple(inserts[end] for end in sorted(inserts))
        if missing:
            return result("INCOMPLETE", "MISSING_MINUTES", inserted, merged, missing)
        if inserted:
            return result("REPAIRED", "COMPLETE_PREFIX", inserted, merged)
        return result("NOOP", "COMPLETE_PREFIX", (), merged)
    except _Invalid as error:
        return result("BLOCKED", str(error))
    except (TypeError, ValueError, OverflowError, AttributeError):
        # Malformed input or unsupported dates must not partially apply a batch.
        return result("BLOCKED", "INVALID_REPAIR_INPUT")
