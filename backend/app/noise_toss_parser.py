"""Offline, one-page Toss unadjusted-candle parsing; no broker or file access.

The request must be retained alongside the exact response body. This validates
supplied capture integrity, not receipt authenticity. A page cannot attest full
session coverage, pagination completeness, or corporate-action context.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from backend.app.domain import Bar, iso, timestamp
from backend.app.market import NY, calendar

VERSION = "toss-noise-capture-v1"
SPEC_SHA256 = "7e753c21dc4b938d8f9610ce3efd6542783018977cb030e39db5a006f5b59d40"
MAX_BYTES = 20 * 1024 * 1024
MAX_CURSOR = 1024
_FIELDS = ("openPrice", "highPrice", "lowPrice", "closePrice", "volume")
_CANDLE_KEYS = {"timestamp", "currency", *_FIELDS}


class TossNoiseParserError(ValueError):
    """Fixed errors only; raw responses, credentials and cursors are not logged."""


def _fail(code):
    raise TossNoiseParserError("NOISE_TOSS_" + code)


def _keys(value, expected, code):
    if type(value) is not dict or set(value) != expected:
        _fail(code)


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


def _tree(value):
    if value is None or type(value) in (str, int, bool):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _tree(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _tree(item)
        return
    _fail("JSON_INVALID")


def _decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail("JSON_DUPLICATE_KEY")
            result[key] = value
        return result

    def constant(_value):
        _fail("JSON_NONFINITE")

    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
        _tree(result)
        return result
    except TossNoiseParserError:
        raise
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        _fail("JSON_INVALID")


def _decimal(value, *, volume=False):
    if type(value) is not str or not 1 <= len(value) <= 30 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        _fail("DECIMAL_INVALID")
    try:
        number = Decimal(value)
        if (not number.is_finite() or number < 0 or not volume and number == 0
                or volume and number != number.to_integral_value()):
            _fail("DECIMAL_INVALID")
        return number
    except (InvalidOperation, ValueError, OverflowError):
        _fail("DECIMAL_INVALID")


def parse_toss_capture(capture, *, as_of):
    """Normalize finalized regular-session rows; retain an opaque next cursor.

    Metadata is an exact wire-query mapping, so count is a canonical decimal
    string. The caller must not print next_before as diagnostic/error text.
    Its hash is provided for diagnostics. No pagination or authentication occurs.
    """
    _keys(capture, {"schema_version", "request", "response", "raw"}, "CAPTURE_INVALID")
    if type(capture["schema_version"]) is not int or capture["schema_version"] != 1:
        _fail("CAPTURE_INVALID")
    request, response, raw = capture["request"], capture["response"], capture["raw"]
    _keys(request, {"method", "origin", "path", "query"}, "REQUEST_INVALID")
    _keys(response, {"status", "received_at", "payload_sha256", "body_size"}, "RESPONSE_INVALID")
    if (request["method"] != "GET" or request["origin"] != "https://openapi.tossinvest.com"
            or request["path"] != "/api/v1/candles"):
        _fail("REQUEST_INVALID")
    query = request["query"]
    _keys(query, {"symbol", "interval", "count", "adjusted", "before"}, "REQUEST_INVALID")
    if (any(type(value) is not str for value in query.values())
            or query["symbol"] not in {"SOXL", "TQQQ"} or query["interval"] not in {"1m", "1d"}
            or query["adjusted"] != "false" or not re.fullmatch(r"[1-9][0-9]{0,2}", query["count"])
            or not 1 <= int(query["count"]) <= 200):
        _fail("REQUEST_INVALID")
    before = _time(query["before"])
    if query["before"] != iso(before):
        _fail("BEFORE_NOT_CANONICAL_UTC")
    if (not isinstance(as_of, datetime) or type(response["received_at"]) is not str
            or type(response["status"]) is not int or response["status"] != 200):
        _fail("RESPONSE_INVALID")
    received = _time(response["received_at"])
    if not before <= received <= _time(as_of):
        _fail("RECEIPT_ORDER_INVALID")
    if (type(raw) is not bytes or not 0 < len(raw) <= MAX_BYTES
            or type(response["body_size"]) is not int or response["body_size"] != len(raw)
            or type(response["payload_sha256"]) is not str
            or not re.fullmatch(r"[a-f0-9]{64}", response["payload_sha256"])):
        _fail("BODY_IDENTITY_INVALID")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != response["payload_sha256"]:
        _fail("BODY_IDENTITY_INVALID")
    payload = _decode(raw)
    _keys(payload, {"result"}, "ENVELOPE_INVALID")
    result = payload["result"]
    if type(result) is not dict or not {"candles"} <= set(result) <= {"candles", "nextBefore"}:
        _fail("ENVELOPE_INVALID")
    candles = result["candles"]
    if type(candles) is not list or len(candles) > int(query["count"]):
        _fail("PAGE_SIZE_INVALID")
    cursor = result.get("nextBefore")
    if cursor is not None and (type(cursor) is not str or not 1 <= len(cursor) <= MAX_CURSOR
                               or any(not 33 <= ord(char) <= 126 for char in cursor)):
        _fail("CURSOR_INVALID")
    rows, exclusions, previous = [], [], None
    for index, candle in enumerate(candles):
        _keys(candle, _CANDLE_KEYS, "CANDLE_INVALID")
        if candle["currency"] != "USD" or type(candle["timestamp"]) is not str:
            _fail("CANDLE_INVALID")
        at = _time(candle["timestamp"])
        if at > before or previous is not None and at >= previous:
            _fail("CANDLE_TIME_ORDER_INVALID")
        previous = at
        values = [_decimal(candle[key], volume=key == "volume") for key in _FIELDS]
        opening_price, high, low, close, volume = values
        if high < max(values[:4]) or low > min(values[:4]):
            _fail("CANDLE_OHLC_INVALID")
        local = at.astimezone(NY)
        day = local.date().isoformat()
        if (at.second or at.microsecond
                or query["interval"] == "1d" and (local.hour or local.minute)):
            _fail("CANDLE_TIMESTAMP_CONVENTION_INVALID")
        try:
            is_session = calendar().is_session(day)
            start = calendar().session_open(day).to_pydatetime() if is_session else None
            end = calendar().session_close(day).to_pydatetime() if is_session else None
        except (ValueError, KeyError, OverflowError):
            _fail("CALENDAR_RANGE_INVALID")
        reason = None
        if not is_session:
            reason = "NON_SESSION_DAY"
        elif query["interval"] == "1m" and not start < at <= end:
            reason = "OUTSIDE_REGULAR_SESSION"
        elif query["interval"] == "1d" and end > received:
            reason = "DAILY_NOT_FINALIZED"
        if reason:
            exclusions.append(dict(row_index=index, day=day, timestamp=iso(at), reason=reason))
        elif query["interval"] == "1m":
            rows.append(Bar(query["symbol"], iso(at), float(opening_price), float(high), float(low),
                            float(close), int(volume), "toss_rest_unadjusted").dict())
        else:
            rows.append(dict(date=day, open=float(opening_price), high=float(high), low=float(low), close=float(close)))
    return dict(
        parser_version=VERSION, symbol=query["symbol"], interval=query["interval"],
        received_at=response["received_at"], raw_sha256=digest, price_basis="unadjusted_usd",
        runtime_eligible=False, reason="CORPORATE_ACTIONS_AND_PAGINATION_REQUIRED",
        rows=list(reversed(rows)), exclusions=exclusions,
        next_before=cursor, next_before_sha256=hashlib.sha256(cursor.encode()).hexdigest() if cursor is not None else None,
        pagination_state=("cursor_missing" if "nextBefore" not in result else "has_more" if cursor is not None else "page_terminal"),
        capture_metadata=dict(schema_version=1, request={**request, "query": dict(query)}, response=dict(response),
                              returned_rows=len(candles), accepted_rows=len(rows), excluded_rows=len(exclusions),
                              timestamp_convention="interval_end" if query["interval"] == "1m" else "new_york_midnight",
                              source_spec_sha256=SPEC_SHA256, corporate_action_completeness="not_attested",
                              complete_session_coverage=False),
    )
