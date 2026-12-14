"""Bounded unadjusted candle pagination and independent calendar coverage.

No client construction, credentials, broker mutations, file writes or service
activation. The collector borrows an existing client; an optional async sink
can preserve each returned original capture before validation or another page.
Corporate actions are deliberately a separate input requirement.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from backend.app.domain import iso, timestamp, utcnow
from backend.app.market import NY, calendar
from backend.app.noise_toss_parser import SPEC_SHA256, _decode, parse_toss_capture
from backend.app.noise_toss_parser import VERSION as PARSER_VERSION

VERSION = "toss-noise-history-v1"
MAX_PAGES = 128
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_SESSIONS = 60


class TossHistoryError(ValueError):
    """Stable errors; no response bodies or private cursor values in messages."""


def _fail(code):
    raise TossHistoryError("NOISE_TOSS_HISTORY_" + code)


def _time(value):
    try:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError
            return value.astimezone(timezone.utc)
        if type(value) is not str:
            raise ValueError
        return timestamp(value)
    except (ValueError, TypeError, AttributeError, OverflowError):
        _fail("TIME_INVALID")


def _window(symbol, interval, start, before, as_of, max_pages):
    if (type(symbol) is not str or symbol not in {"SOXL", "TQQQ"}
            or type(interval) is not str or interval not in {"1m", "1d"}
            or type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES):
        _fail("REQUEST_INVALID")
    start, before, as_of = _time(start), _time(before), _time(as_of)
    if start > before or before > as_of:
        _fail("WINDOW_INVALID")
    try:
        for value in (start, before):
            local = value.astimezone(NY)
            day = local.date().isoformat()
            if value.second or value.microsecond or not calendar().is_session(day):
                _fail("WINDOW_INVALID")
            if interval == "1d":
                if local.hour or local.minute:
                    _fail("WINDOW_INVALID")
            elif not calendar().session_open(day).to_pydatetime() < value <= calendar().session_close(day).to_pydatetime():
                _fail("WINDOW_INVALID")
        days = [str(day.date()) for day in calendar().sessions_in_range(
            start.astimezone(NY).date().isoformat(), before.astimezone(NY).date().isoformat())]
    except (ValueError, KeyError, OverflowError):
        _fail("WINDOW_INVALID")
    if not 1 <= len(days) <= MAX_SESSIONS:
        _fail("WINDOW_TOO_LARGE")
    expected = []
    for day in days:
        if interval == "1d":
            value = datetime.fromisoformat(day).replace(tzinfo=NY).astimezone(timezone.utc)
            expected.append(iso(value))
        else:
            opening = calendar().session_open(day).to_pydatetime()
            closing = calendar().session_close(day).to_pydatetime()
            count = int((closing - opening).total_seconds() / 60)
            expected.extend(iso(at) for index in range(1, count + 1)
                            if start <= (at := opening + timedelta(minutes=index)) <= before)
    return start, before, as_of, days, expected


def _raw_rows(capture):
    # Called only after the strict parser verified these same immutable bytes.
    # Decimal equality catches revisions too small to survive float conversion,
    # including rows that the strategy excludes as extended-hours data.
    candles = _decode(capture["raw"])["result"]["candles"]
    return [(iso(_time(row["timestamp"])), tuple(Decimal(row[key]) for key in
             ("openPrice", "highPrice", "lowPrice", "closePrice", "volume"))) for row in candles]


def validate_history(captures, *, symbol, interval, start, before, as_of, max_pages=MAX_PAGES):
    """Rebuild a contiguous page chain and report actual requested coverage.

    Valid partial histories are returned as incomplete. Malformed, reordered,
    revised or stalled pages raise. Cursor termination never fills missing
    calendar rows, and a complete grid alone never invents cursor termination.
    """
    start, before, as_of, days, expected = _window(symbol, interval, start, before, as_of, max_pages)
    if type(captures) is not list or not 1 <= len(captures) <= max_pages:
        _fail("CAPTURES_INVALID")
    total_bytes = 0
    for capture in captures:
        if type(capture) is not dict or type(capture.get("raw")) is not bytes:
            _fail("CAPTURES_INVALID")
        total_bytes += len(capture["raw"])
    if total_bytes > MAX_TOTAL_BYTES:
        _fail("TOTAL_SIZE_EXCEEDED")

    cursor, previous_min, previous_receipt = iso(before), None, None
    raw_seen, normalized, page_records, exclusions = {}, {}, [], []
    seen_requests, duplicates, pagination_complete = set(), 0, False
    stop_reason = "MORE_PAGES_REQUIRED"
    for index, capture in enumerate(captures):
        if pagination_complete or stop_reason == "CURSOR_MISSING":
            _fail("TRAILING_PAGE")
        parsed = parse_toss_capture(capture, as_of=as_of)
        query = capture["request"]["query"]
        if (parsed["symbol"] != symbol or parsed["interval"] != interval
                or query["count"] != "200" or query["before"] != cursor):
            _fail("PAGE_REQUEST_MISMATCH")
        if cursor in seen_requests:
            _fail("CURSOR_CYCLE")
        seen_requests.add(cursor)
        received = _time(parsed["received_at"])
        if previous_receipt is not None and received < previous_receipt:
            _fail("RECEIPT_ORDER_INVALID")
        previous_receipt = received
        raw_rows = _raw_rows(capture)
        raw_min = _time(raw_rows[-1][0]) if raw_rows else None
        raw_max = _time(raw_rows[0][0]) if raw_rows else None
        for key, values in raw_rows:
            if key in raw_seen:
                if raw_seen[key] != values:
                    _fail("DUPLICATE_CONFLICT")
                duplicates += 1
            else:
                raw_seen[key] = values
        if raw_min is not None and previous_min is not None and raw_min >= previous_min:
            _fail("PAGE_STALLED")
        for row in parsed["rows"]:
            key = (row["time"] if interval == "1m" else
                   iso(datetime.fromisoformat(row["date"]).replace(tzinfo=NY)))
            if iso(start) <= key <= iso(before):
                normalized[key] = row
        exclusions.extend(dict(page=index + 1, **item) for item in parsed["exclusions"])
        state = parsed["pagination_state"]
        next_cursor = parsed["next_before"]
        next_time = None
        if state == "has_more":
            try:
                next_time = _time(next_cursor)
            except TossHistoryError:
                _fail("UNSUPPORTED_CURSOR")
            reached = raw_min is not None and raw_min <= start
            if raw_min is None or next_time > raw_min or not reached and next_time >= _time(cursor):
                _fail("CURSOR_NOT_PROGRESSING")
            cursor = iso(next_time)
            if cursor in seen_requests and not reached:
                _fail("CURSOR_CYCLE")
        page_records.append(dict(
            page=index + 1, raw_sha256=parsed["raw_sha256"], received_at=parsed["received_at"],
            request=dict(query), first_raw_time=iso(raw_min) if raw_min is not None else None,
            last_raw_time=iso(raw_max) if raw_max is not None else None,
            returned_rows=len(raw_rows), accepted_rows=len(parsed["rows"]),
            next_before_sha256=parsed["next_before_sha256"], pagination_state=state))
        if state == "cursor_missing":
            stop_reason = "CURSOR_MISSING"
        elif raw_min is not None and raw_min <= start:
            pagination_complete, stop_reason = True, "START_REACHED"
        elif state == "page_terminal":
            pagination_complete, stop_reason = True, "PROVIDER_EXHAUSTED"
        elif index + 1 == max_pages:
            stop_reason = "PAGE_LIMIT"
        if raw_min is not None:
            previous_min = raw_min

    missing = [key for key in expected if key not in normalized]
    rows = [normalized[key] for key in expected if key in normalized]
    sessions = []
    if interval == "1m":
        for day in days:
            opening = calendar().session_open(day).to_pydatetime()
            closing = calendar().session_close(day).to_pydatetime()
            day_expected = [iso(opening + timedelta(minutes=index))
                            for index in range(1, int((closing - opening).total_seconds() / 60) + 1)]
            requested = [key for key in day_expected if iso(start) <= key <= iso(before)]
            bars = [normalized[key] for key in requested if key in normalized]
            complete = (requested == day_expected and len(bars) == len(day_expected) and closing <= previous_receipt)
            sessions.append(dict(day=day, bars=bars, complete_session=complete,
                                 requested_bars=len(requested), expected_session_bars=len(day_expected)))
    coverage_complete = not missing
    complete = coverage_complete and pagination_complete
    return dict(schema_version=1, version=VERSION, parser_version=PARSER_VERSION,
                source_spec_sha256=SPEC_SHA256, symbol=symbol, interval=interval,
                start=iso(start), before=iso(before), as_of=iso(as_of), max_pages=max_pages,
                price_basis="unadjusted_usd", received_at=iso(previous_receipt),
                rows=rows, sessions=sessions, missing_times=missing, exclusions=exclusions,
                coverage_complete=coverage_complete, pagination_complete=pagination_complete,
                complete=complete, stop_reason=stop_reason, pages=page_records,
                total_body_bytes=total_bytes, unique_raw_rows=len(raw_seen), duplicate_rows=duplicates,
                runtime_eligible=False,
                reason="CORPORATE_ACTIONS_REQUIRED" if complete else "HISTORY_INCOMPLETE")


async def collect_history(client, *, symbol, interval, start, before, max_pages=MAX_PAGES, on_capture=None):
    """Collect through a borrowed client; never close it or return partial success on error.

    A requested grid may still be incomplete when the source ends or the page
    limit is reached. The caller must inspect report.complete. Exceptions and
    cancellation stop immediately; a sink failure prevents any next request.
    """
    started = utcnow()
    start, before, _, _, _ = _window(symbol, interval, start, before, started, max_pages)
    if on_capture is not None and not callable(on_capture):
        _fail("SINK_INVALID")
    captures, cursor, report = [], iso(before), None
    for _ in range(max_pages):
        capture = await client.candle_capture(symbol, interval, cursor, count=200)
        # Freeze metadata before exposing a separate copy to a caller callback.
        capture = deepcopy(capture)
        captures.append(capture)
        # Preserve returned bytes before semantic validation can reject a page.
        # Adapter HTTP/decoding failures have no returned capture to preserve.
        if on_capture is not None:
            await on_capture(deepcopy(capture))
        report = validate_history(captures, symbol=symbol, interval=interval, start=start,
                                  before=before, as_of=utcnow(), max_pages=max_pages)
        if _time(captures[0]["response"]["received_at"]) < started:
            _fail("RECEIPT_BEFORE_COLLECTION")
        if report["pagination_complete"] or report["stop_reason"] in {"CURSOR_MISSING", "PAGE_LIMIT"}:
            break
        # Already validated as an aware timestamp by the history validator.
        parsed = parse_toss_capture(capture, as_of=_time(report["as_of"]))
        cursor = iso(_time(parsed["next_before"]))
    return dict(captures=captures, report=report)
