"""Toss source parsing with synthetic captures; no authentication or HTTP."""
import hashlib
import json
from copy import deepcopy
from datetime import timedelta

import pytest

from backend.app.domain import iso, timestamp
from backend.app.market import NY, calendar
from backend.app.noise_toss_parser import TossNoiseParserError, parse_toss_capture


def candle(at, **changes):
    return {"timestamp": at.isoformat(), "openPrice": "100.00", "highPrice": "103.00", "lowPrice": "99.00",
            "closePrice": "102.00", "volume": "1000", "currency": "USD", **changes}


def capture_fixture(day="2026-08-03", *, interval="1m", rows=None, cursor=None):
    opening, closing = calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
    received = closing + timedelta(minutes=10)
    if rows is None:
        rows = ([candle(opening + timedelta(minutes=2)), candle(opening + timedelta(minutes=1))]
                if interval == "1m" else [candle(opening.astimezone(NY).replace(hour=0, minute=0))])
    body = {"result": {"candles": rows, "nextBefore": cursor}}
    raw = json.dumps(body, separators=(",", ":")).encode()
    capture = dict(schema_version=1,
                   request=dict(method="GET", origin="https://openapi.tossinvest.com", path="/api/v1/candles",
                                query=dict(symbol="SOXL", interval=interval, count="200", adjusted="false", before=iso(closing))),
                   response=dict(status=200, received_at=iso(received), payload_sha256=hashlib.sha256(raw).hexdigest(),
                                 body_size=len(raw)), raw=raw)
    return capture, received


def rebody(capture, body):
    raw = json.dumps(body, separators=(",", ":")).encode()
    capture["raw"] = raw
    capture["response"].update(payload_sha256=hashlib.sha256(raw).hexdigest(), body_size=len(raw))


@pytest.mark.parametrize("day", ["2026-08-03", "2026-03-09", "2026-11-27"])
def test_minute_endstamps_are_retained_and_rows_sorted_chronologically(day):
    capture, as_of = capture_fixture(day, cursor="opaque-next-page-1")
    original = deepcopy(capture)
    parsed = parse_toss_capture(capture, as_of=as_of)
    opening = calendar().session_open(day).to_pydatetime()
    assert [timestamp(row["time"]) for row in parsed["rows"]] == [opening + timedelta(minutes=1), opening + timedelta(minutes=2)]
    assert all(row["symbol"] == "SOXL" and row["volume"] == 1000 for row in parsed["rows"])
    assert parsed["price_basis"] == "unadjusted_usd"
    assert parsed["runtime_eligible"] is False and parsed["reason"] == "CORPORATE_ACTIONS_AND_PAGINATION_REQUIRED"
    assert parsed["next_before"] == "opaque-next-page-1"
    assert parsed["next_before_sha256"] == hashlib.sha256(b"opaque-next-page-1").hexdigest()
    assert parsed["capture_metadata"]["returned_rows"] == 2
    assert parsed["capture_metadata"]["complete_session_coverage"] is False
    parsed["capture_metadata"]["request"]["query"]["adjusted"] = "changed"
    assert capture == original


def test_exact_close_is_regular_but_session_open_and_premarket_ends_are_excluded():
    day = "2026-11-27"
    opening, closing = calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
    rows = [candle(closing), candle(opening + timedelta(minutes=1)), candle(opening), candle(opening - timedelta(minutes=1))]
    capture, as_of = capture_fixture(day, rows=rows)
    parsed = parse_toss_capture(capture, as_of=as_of)
    assert len(parsed["rows"]) == 2 and len(parsed["exclusions"]) == 2
    assert all(row["reason"] == "OUTSIDE_REGULAR_SESSION" for row in parsed["exclusions"])
    assert parsed["capture_metadata"]["returned_rows"] == 4


def test_daily_trade_date_is_ny_midnight_and_requires_session_close_receipt():
    capture, as_of = capture_fixture(interval="1d")
    parsed = parse_toss_capture(capture, as_of=as_of)
    assert parsed["rows"] == [dict(date="2026-08-03", open=100., high=103., low=99., close=102.)]
    during = calendar().session_open("2026-08-03").to_pydatetime() + timedelta(minutes=30)
    capture["request"]["query"]["before"] = iso(during)
    capture["response"]["received_at"] = iso(during)
    partial = parse_toss_capture(capture, as_of=during)
    assert partial["rows"] == [] and partial["exclusions"][0]["reason"] == "DAILY_NOT_FINALIZED"


def test_non_session_daily_is_excluded_without_changing_its_date():
    weekend = timestamp("2026-08-02T00:00:00-04:00")
    capture, as_of = capture_fixture(interval="1d", rows=[candle(weekend)])
    parsed = parse_toss_capture(capture, as_of=as_of)
    assert parsed["rows"] == [] and parsed["exclusions"][0]["reason"] == "NON_SESSION_DAY"
    assert parsed["exclusions"][0]["day"] == "2026-08-02"


@pytest.mark.parametrize("cursor,present,state", [(None, True, "page_terminal"), (None, False, "cursor_missing"),
                                                 ("opaque", True, "has_more")])
def test_empty_page_and_optional_cursor_never_claim_complete_history(cursor, present, state):
    capture, as_of = capture_fixture(rows=[], cursor=cursor)
    if not present:
        body = json.loads(capture["raw"])
        body["result"].pop("nextBefore")
        rebody(capture, body)
    parsed = parse_toss_capture(capture, as_of=as_of)
    assert parsed["pagination_state"] == state and parsed["rows"] == []
    assert parsed["runtime_eligible"] is False


@pytest.mark.parametrize("field,value", [
    ("symbol", "AAPL"), ("symbol", []), ("interval", "5m"), ("count", 200), ("count", True),
    ("count", "0200"), ("count", "+2"), ("count", "0"), ("count", "201"), ("adjusted", "true"),
    ("adjusted", False), ("before", "2026-08-03T20:00:00Z"), ("before", "2026-08-03T20:00:00"),
])
def test_exact_wire_query_rejects_reinterpretation(field, value):
    capture, as_of = capture_fixture()
    capture["request"]["query"][field] = value
    with pytest.raises(TossNoiseParserError):
        parse_toss_capture(capture, as_of=as_of)


@pytest.mark.parametrize("field,value", [("method", "POST"), ("origin", "https://example.invalid"),
                                       ("path", "/api/v1/accounts")])
def test_only_exact_official_candle_request_identity_is_supported(field, value):
    capture, as_of = capture_fixture()
    capture["request"][field] = value
    with pytest.raises(TossNoiseParserError, match="REQUEST_INVALID"):
        parse_toss_capture(capture, as_of=as_of)


@pytest.mark.parametrize("change", ["extra_query", "extra_capture", "bool_schema", "status", "body_size",
                                    "bool_size", "hash", "bytearray", "after_asof", "before_after_receipt", "naive_asof"])
def test_capture_integrity_receipt_order_and_schema(change):
    capture, as_of = capture_fixture()
    if change == "extra_query":
        capture["request"]["query"]["accountSeq"] = "forbidden"
    elif change == "extra_capture":
        capture["verified"] = True
    elif change == "bool_schema":
        capture["schema_version"] = True
    elif change == "status":
        capture["response"]["status"] = 401
    elif change == "body_size":
        capture["response"]["body_size"] += 1
    elif change == "bool_size":
        capture["response"]["body_size"] = True
    elif change == "hash":
        capture["response"]["payload_sha256"] = "0" * 64
    elif change == "bytearray":
        capture["raw"] = bytearray(capture["raw"])
    elif change == "after_asof":
        as_of -= timedelta(seconds=1)
    elif change == "before_after_receipt":
        capture["request"]["query"]["before"] = iso(as_of + timedelta(seconds=1))
    else:
        as_of = as_of.replace(tzinfo=None)
    with pytest.raises(TossNoiseParserError):
        parse_toss_capture(capture, as_of=as_of)


@pytest.mark.parametrize("field,value", [
    ("openPrice", 100), ("openPrice", True), ("openPrice", "0"), ("closePrice", "NaN"),
    ("closePrice", "Infinity"), ("closePrice", "1e2"), ("closePrice", " 102"), ("closePrice", "+102"),
    ("closePrice", "1" * 31), ("volume", "-1"), ("volume", "1.5"), ("volume", 1000),
    ("currency", "KRW"), ("highPrice", "1"), ("lowPrice", "200"),
])
def test_documented_decimal_strings_currency_and_ohlc_are_strict(field, value):
    capture, as_of = capture_fixture()
    body = json.loads(capture["raw"])
    body["result"]["candles"][0][field] = value
    rebody(capture, body)
    with pytest.raises(TossNoiseParserError):
        parse_toss_capture(capture, as_of=as_of)


def test_integral_decimal_volume_and_zero_volume_minute_remain_observations():
    capture, as_of = capture_fixture()
    body = json.loads(capture["raw"])
    body["result"]["candles"][0]["volume"] = "1000.0"
    body["result"]["candles"][1]["volume"] = "0"
    rebody(capture, body)
    parsed = parse_toss_capture(capture, as_of=as_of)
    assert [row["volume"] for row in parsed["rows"]] == [0, 1000]


@pytest.mark.parametrize("change", ["ascending", "duplicate_same", "duplicate_conflict", "beyond_before",
                                    "seconds", "too_many", "numeric_timestamp", "extra_candle"])
def test_page_order_bounds_and_endstamp_contract(change):
    capture, as_of = capture_fixture()
    body = json.loads(capture["raw"])
    rows = body["result"]["candles"]
    if change == "ascending":
        rows.reverse()
    elif change.startswith("duplicate"):
        rows[1] = deepcopy(rows[0])
        if change == "duplicate_conflict":
            rows[1]["closePrice"] = "101"
    elif change == "beyond_before":
        rows[0]["timestamp"] = iso(timestamp(capture["request"]["query"]["before"]) + timedelta(minutes=1))
    elif change == "seconds":
        rows[0]["timestamp"] = iso(timestamp(rows[0]["timestamp"]) + timedelta(seconds=1))
    elif change == "too_many":
        capture["request"]["query"]["count"] = "1"
    elif change == "numeric_timestamp":
        rows[0]["timestamp"] = 123
    else:
        rows[0]["symbol"] = "SOXL"
    rebody(capture, body)
    with pytest.raises(TossNoiseParserError):
        parse_toss_capture(capture, as_of=as_of)


def test_daily_utc_midnight_is_not_silently_assumed_to_mean_new_york_trade_date():
    capture, as_of = capture_fixture(interval="1d", rows=[candle(timestamp("2026-08-03T00:00:00+00:00"))])
    with pytest.raises(TossNoiseParserError, match="TIMESTAMP_CONVENTION"):
        parse_toss_capture(capture, as_of=as_of)


@pytest.mark.parametrize("cursor", ["", "x" * 1025, "private\nvalue", "has space", 123, [], "한글"])
def test_cursor_is_bounded_opaque_and_error_does_not_echo_it(cursor, capsys):
    capture, as_of = capture_fixture(cursor=cursor)
    with pytest.raises(TossNoiseParserError, match="^NOISE_TOSS_CURSOR_INVALID$"):
        parse_toss_capture(capture, as_of=as_of)
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("raw", [b'{"result":{},"result":{}}', b'{"result":{"candles":[],"x":NaN}}',
                                 b'{"result":{"candles":[],"x":1e999}}', b'{"result":null}',
                                 b'{"result":{"candles":[]},"error":null}', b'\xff'])
def test_strict_json_and_single_success_envelope(raw):
    capture, as_of = capture_fixture()
    capture["raw"] = raw
    capture["response"].update(body_size=len(raw), payload_sha256=hashlib.sha256(raw).hexdigest())
    with pytest.raises(TossNoiseParserError):
        parse_toss_capture(capture, as_of=as_of)
