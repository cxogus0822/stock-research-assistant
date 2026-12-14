"""Strict offline Yahoo chart normalization, never a live price-basis attestation.

Local archive receipts establish when these exact bytes were recorded, not a
signed provider publication time. Returned corporate actions are observations;
missing events do not prove there were no corporate actions. This parser uses
quote OHLC, never adjclose, and does not reconstruct historical unadjusted prices.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from backend.app.domain import Bar, iso, timestamp
from backend.app.market import NY, calendar

VERSION = "yahoo-noise-offline-v1"
MAX_BYTES = 20 * 1024 * 1024
_RECEIPT_KEYS = {"schema_version", "provider", "symbol", "interval", "status", "received_at",
                 "request_sha256", "data_sha256", "path", "timestamp_count", "first_timestamp", "last_timestamp"}
_QUOTE_KEYS = {"open", "high", "low", "close", "volume"}
_HEX = re.compile(r"[a-f0-9]{64}")


class YahooNoiseParserError(ValueError):
    """Fixed public errors; no arbitrary payload or exception details."""


def _fail(code):
    raise YahooNoiseParserError("NOISE_YAHOO_" + code)


def _strict_tree(value):
    if value is None or type(value) in (bool, int, str):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _strict_tree(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _strict_tree(item)
        return
    _fail("JSON_INVALID")


def _decode(raw):
    if type(raw) is not bytes or not raw or len(raw) > MAX_BYTES:
        _fail("RAW_SIZE_INVALID")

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
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
        _strict_tree(value)
        return value
    except YahooNoiseParserError:
        raise
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        _fail("JSON_INVALID")


def _aware(value):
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


def _epoch(value):
    if type(value) is not int or value <= 0:
        _fail("TIMESTAMP_INVALID")
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        _fail("TIMESTAMP_INVALID")


def _finite(value, *, positive=False):
    try:
        return type(value) in (int, float) and math.isfinite(value) and (value > 0 if positive else value >= 0)
    except OverflowError:
        return False


def _request_url(symbol, interval):
    query = urlencode({"range": "60d" if interval == "5m" else "2y", "interval": interval,
                       "includePrePost": "false", "events": "div,splits"})
    return "https://query1.finance.yahoo.com/v8/finance/chart/" + symbol + "?" + query


def _day_bounds(at):
    day = at.astimezone(NY).date().isoformat()
    try:
        if not calendar().is_session(day):
            return day, None, None
        return day, calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
    except (ValueError, KeyError, OverflowError):
        _fail("CALENDAR_RANGE_INVALID")


def _events(result):
    events = result.get("events", {})
    if type(events) is not dict or set(events) - {"dividends", "splits"}:
        _fail("EVENTS_INVALID")
    normalized = {"dividends": {}, "splits": {}}
    for kind, items in events.items():
        if type(items) is not dict:
            _fail("EVENTS_INVALID")
        for key, item in items.items():
            expected = {"date", "amount"} if kind == "dividends" else {"date", "numerator", "denominator", "splitRatio"}
            if type(item) is not dict or set(item) != expected or not re.fullmatch(r"[1-9][0-9]*", key):
                _fail("EVENTS_INVALID")
            at = _epoch(item["date"])
            if int(key) != item["date"]:
                _fail("EVENT_DATE_MISMATCH")
            day, start, _ = _day_bounds(at)
            if start is None or day in normalized[kind]:
                _fail("EVENT_DAY_INVALID")
            if kind == "dividends":
                if not _finite(item["amount"]):
                    _fail("DIVIDEND_INVALID")
                value = float(item["amount"])
            else:
                if (not _finite(item["numerator"], positive=True)
                        or not _finite(item["denominator"], positive=True)
                        or type(item["splitRatio"]) is not str
                        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?:[0-9]+(?:\.[0-9]+)?", item["splitRatio"])):
                    _fail("SPLIT_INVALID")
                try:
                    left, right = map(Decimal, item["splitRatio"].split(":"))
                    numerator, denominator = Decimal(str(item["numerator"])), Decimal(str(item["denominator"]))
                    if left <= 0 or right <= 0 or left * denominator != right * numerator:
                        _fail("SPLIT_RATIO_MISMATCH")
                    value = float(numerator / denominator)
                except (InvalidOperation, ZeroDivisionError, OverflowError):
                    _fail("SPLIT_INVALID")
                if not _finite(value, positive=True):
                    _fail("SPLIT_INVALID")
            normalized[kind][day] = value
    return normalized, events


def parse_yahoo(raw: bytes, receipt: dict, *, as_of: datetime) -> dict:
    """Verify exact supplied archive bytes and normalize finalized market rows.

    No I/O is performed. This deliberately cannot return an executable
    NoiseAreaContext: Yahoo quote OHLC has no attested unadjusted_usd basis.
    """
    if type(receipt) is not dict or set(receipt) != _RECEIPT_KEYS:
        _fail("RECEIPT_SCHEMA_INVALID")
    _strict_tree(receipt)
    if (type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
            or receipt["provider"] != "Yahoo" or receipt["status"] != "ok"
            or type(receipt["symbol"]) is not str or receipt["symbol"] not in {"SOXL", "TQQQ"}
            or type(receipt["interval"]) is not str or receipt["interval"] not in {"5m", "1d"}
            or any(type(receipt[key]) is not str or not _HEX.fullmatch(receipt[key])
                   for key in ("request_sha256", "data_sha256"))
            or any(type(receipt[key]) is not int or receipt[key] <= 0
                   for key in ("timestamp_count", "first_timestamp", "last_timestamp"))):
        _fail("RECEIPT_SCHEMA_INVALID")
    if not isinstance(as_of, datetime) or type(receipt["received_at"]) is not str:
        _fail("TIME_INVALID")
    received = _aware(receipt["received_at"])
    if received > _aware(as_of):
        _fail("RECEIPT_AFTER_ASOF")
    symbol, interval = receipt["symbol"], receipt["interval"]
    url = _request_url(symbol, interval)
    if hashlib.sha256(url.encode()).hexdigest() != receipt["request_sha256"]:
        _fail("REQUEST_HASH_MISMATCH")
    payload = _decode(raw)
    digest = hashlib.sha256(raw).hexdigest()
    if receipt["data_sha256"] != digest or receipt["path"] != "raw/" + digest + ".json":
        _fail("RAW_HASH_MISMATCH")
    try:
        if type(payload) is not dict or set(payload) != {"chart"}:
            _fail("ENVELOPE_INVALID")
        chart = payload["chart"]
        if (type(chart) is not dict or set(chart) != {"result", "error"} or chart["error"] is not None
                or type(chart["result"]) is not list or len(chart["result"]) != 1):
            _fail("ENVELOPE_INVALID")
        result = chart["result"][0]
        if type(result) is not dict:
            _fail("ENVELOPE_INVALID")
        meta = result["meta"]
        if (type(meta) is not dict or meta["symbol"] != symbol or meta["currency"] != "USD"
                or meta["exchangeTimezoneName"] != "America/New_York" or meta["dataGranularity"] != interval
                or meta["range"] != ("60d" if interval == "5m" else "2y")):
            _fail("IDENTITY_INVALID")
        stamps = result["timestamp"]
        if type(stamps) is not list or not stamps:
            _fail("TIMESTAMP_INVALID")
        times = [_epoch(value) for value in stamps]
        if any(left >= right for left, right in zip(stamps, stamps[1:])):
            _fail("TIMESTAMP_ORDER_INVALID")
        if times[-1] > received:
            _fail("FUTURE_QUOTE_TIMESTAMP")
        if (len(stamps), stamps[0], stamps[-1]) != (receipt["timestamp_count"], receipt["first_timestamp"], receipt["last_timestamp"]):
            _fail("RECEIPT_COUNTS_MISMATCH")
        indicators = result["indicators"]
        quotes = indicators["quote"]
        if type(quotes) is not list or len(quotes) != 1 or type(quotes[0]) is not dict or set(quotes[0]) != _QUOTE_KEYS:
            _fail("QUOTE_INVALID")
        quote = quotes[0]
        if any(type(values) is not list or len(values) != len(stamps) for values in quote.values()):
            _fail("QUOTE_LENGTH_INVALID")
        if "adjclose" in indicators:
            adjusted = indicators["adjclose"]
            if (type(adjusted) is not list or len(adjusted) != 1 or type(adjusted[0]) is not dict
                    or set(adjusted[0]) != {"adjclose"} or type(adjusted[0]["adjclose"]) is not list
                    or len(adjusted[0]["adjclose"]) != len(stamps)
                    or any(value is not None and not _finite(value, positive=True) for value in adjusted[0]["adjclose"])):
                _fail("ADJCLOSE_INVALID")
        rows = []
        for i, at in enumerate(times):
            values = {key: quote[key][i] for key in _QUOTE_KEYS}
            if any(value is not None and not _finite(value, positive=key != "volume") for key, value in values.items()):
                _fail("QUOTE_VALUE_INVALID")
            if all(value is not None for value in values.values()):
                prices = [values[key] for key in ("open", "high", "low", "close")]
                if values["high"] < max(prices) or values["low"] > min(prices):
                    _fail("QUOTE_OHLC_INVALID")
            rows.append((at, values))
        actions, original_events = _events(result)
    except YahooNoiseParserError:
        raise
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OverflowError):
        _fail("PAYLOAD_INVALID")

    sessions, daily, exclusions = [], [], []
    ignored = 0
    grouped = defaultdict(list)
    for at, values in rows:
        day, opening, closing = _day_bounds(at)
        if opening is None or interval == "5m" and not opening <= at < closing:
            ignored += 1
            continue
        grouped[day].append((at, values))
    if grouped:
        expected_days = [str(day.date()) for day in calendar().sessions_in_range(min(grouped), max(grouped))]
        for day in expected_days:
            opening, closing = calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
            items = grouped.get(day, [])
            count = int((closing - opening).total_seconds() / 300) if interval == "5m" else 1
            codes = []
            if closing > received:
                codes.append("SESSION_NOT_FINALIZED")
            if len(items) != count:
                codes.append("MISSING_OR_EXTRA_BARS")
            if any(any(value is None for value in values.values()) for _, values in items):
                codes.append("NULL_QUOTE")
            if interval == "5m":
                expected = [opening + timedelta(minutes=5 * i) for i in range(count)]
                if [at for at, _ in items] != expected:
                    codes.append("OFF_GRID_OR_MISSING_MINUTES")
                if any(values["volume"] == 0 for _, values in items):
                    codes.append("ZERO_VOLUME_BAR")
            elif any(at != opening for at, _ in items):
                codes.append("DAILY_TIMESTAMP_CONVENTION_MISMATCH")
            if codes:
                exclusions.append(dict(day=day, reason=codes[0], codes=codes, observed_bars=len(items), expected_bars=count))
                continue
            if interval == "5m":
                bars = [Bar(symbol, iso(at + timedelta(minutes=5)),
                            *[float(values[key]) for key in ("open", "high", "low", "close", "volume")],
                            "yahoo_5m").dict() for at, values in items]
                sessions.append(dict(day=day, interval=5, bars=bars))
            else:
                daily.append(dict(date=day, **{key: float(items[0][1][key]) for key in ("open", "high", "low", "close")}))
    return dict(
        parser_version=VERSION, symbol=symbol, interval=interval, received_at=receipt["received_at"],
        raw_sha256=digest, price_basis="yahoo_chart_quote_usd", runtime_eligible=False,
        reason="PRICE_BASIS_NOT_ATTESTED", sessions=sessions, exclusions=exclusions, daily=daily,
        dividends=actions["dividends"], splits=actions["splits"],
        coverage=dict(
            source_receipt=dict(receipt), request_url=url, request_sha256=receipt["request_sha256"],
            source_meta={key: meta[key] for key in ("symbol", "currency", "exchangeTimezoneName", "dataGranularity", "range")},
            timestamp_count=len(stamps), first_timestamp=stamps[0], last_timestamp=stamps[-1],
            first_finalized_day=(sessions[0]["day"] if sessions else daily[0]["date"] if daily else None),
            last_finalized_day=(sessions[-1]["day"] if sessions else daily[-1]["date"] if daily else None),
            timestamp_convention="start_to_end_5m" if interval == "5m" else "exchange_local_session_open_date",
            ignored_outside_regular_count=ignored, corporate_action_completeness="not_attested",
            event_types_returned=sorted(original_events),
            event_counts={key: len(value) for key, value in original_events.items()},
            returned_events=json.loads(json.dumps(original_events)),
            price_field="indicators.quote[0]", adjclose_used=False,
        ),
    )
