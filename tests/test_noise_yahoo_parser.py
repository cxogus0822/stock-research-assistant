"""Deterministic synthetic source validation; no HTTP, socket, account or service."""
import hashlib
import json
from copy import deepcopy
from datetime import timedelta
from urllib.parse import urlencode

import pytest

from backend.app.domain import timestamp
from backend.app.market import calendar
from backend.app.noise_yahoo_parser import YahooNoiseParserError, parse_yahoo


def source_fixture(day="2026-08-03", *, symbol="SOXL", interval="5m"):
    opening, closing = calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
    count = int((closing - opening).total_seconds() / 300) if interval == "5m" else 1
    stamps = [int((opening + timedelta(minutes=5 * i)).timestamp()) for i in range(count)]
    quote = {key: [value] * count for key, value in dict(open=100., high=103., low=99., close=102., volume=1000.).items()}
    indicators = {"quote": [quote]}
    if interval == "1d":
        indicators["adjclose"] = [{"adjclose": [97.] * count}]
    payload = {"chart": {"error": None, "result": [{
        "meta": dict(symbol=symbol, currency="USD", exchangeTimezoneName="America/New_York",
                     dataGranularity=interval, range="60d" if interval == "5m" else "2y"),
        "timestamp": stamps, "indicators": indicators,
    }]}}
    return payload, closing + timedelta(minutes=10)


def bind(payload, received):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    result = payload["chart"]["result"][0]
    symbol, interval = result["meta"]["symbol"], result["meta"]["dataGranularity"]
    query = urlencode({"range": "60d" if interval == "5m" else "2y", "interval": interval,
                       "includePrePost": "false", "events": "div,splits"})
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + symbol + "?" + query
    sha = hashlib.sha256(raw).hexdigest()
    receipt = dict(schema_version=1, provider="Yahoo", symbol=symbol, interval=interval, status="ok",
                   received_at=received.isoformat(), request_sha256=hashlib.sha256(url.encode()).hexdigest(),
                   data_sha256=sha, path="raw/" + sha + ".json", timestamp_count=len(result["timestamp"]),
                   first_timestamp=min(result["timestamp"]), last_timestamp=max(result["timestamp"]))
    return raw, receipt


def result_for(payload, received):
    raw, receipt = bind(payload, received)
    return parse_yahoo(raw, receipt, as_of=received)


@pytest.mark.parametrize("day,symbol", [("2026-08-03", "SOXL"), ("2026-03-09", "TQQQ"), ("2026-11-27", "SOXL")])
def test_complete_calendar_sessions_convert_starts_to_ends_without_runtime_claim(day, symbol):
    payload, received = source_fixture(day, symbol=symbol)
    raw, receipt = bind(payload, received)
    original = deepcopy(receipt)
    parsed = parse_yahoo(raw, receipt, as_of=received)
    session = parsed["sessions"][0]
    assert len(session["bars"]) == (42 if day == "2026-11-27" else 78)
    assert timestamp(session["bars"][0]["time"]) == calendar().session_open(day).to_pydatetime() + timedelta(minutes=5)
    assert timestamp(session["bars"][-1]["time"]) == calendar().session_close(day).to_pydatetime()
    assert parsed["price_basis"] == "yahoo_chart_quote_usd"
    assert parsed["runtime_eligible"] is False and parsed["reason"] == "PRICE_BASIS_NOT_ATTESTED"
    assert parsed["coverage"]["corporate_action_completeness"] == "not_attested"
    assert parsed["exclusions"] == [] and parsed["daily"] == []
    assert parsed["dividends"] == parsed["splits"] == {}
    parsed["coverage"]["source_receipt"]["provider"] = "changed"
    assert receipt == original


def test_daily_uses_quote_not_adjclose_and_partial_row_is_never_finalized():
    payload, received = source_fixture(interval="1d")
    finalized = result_for(payload, received)
    assert finalized["daily"] == [dict(date="2026-08-03", open=100., high=103., low=99., close=102.)]
    assert finalized["coverage"]["adjclose_used"] is False
    during = calendar().session_open("2026-08-03").to_pydatetime() + timedelta(minutes=30)
    partial = result_for(payload, during)
    assert partial["daily"] == []
    assert partial["exclusions"][0]["reason"] == "SESSION_NOT_FINALIZED"


@pytest.mark.parametrize("change,code", [
    ("missing", "MISSING_OR_EXTRA_BARS"), ("null", "NULL_QUOTE"),
    ("offgrid", "OFF_GRID_OR_MISSING_MINUTES"), ("zero_volume", "ZERO_VOLUME_BAR"),
])
def test_observed_incomplete_session_is_excluded_without_synthetic_repair(change, code):
    payload, received = source_fixture()
    result = payload["chart"]["result"][0]
    if change == "missing":
        result["timestamp"].pop(3)
        for values in result["indicators"]["quote"][0].values():
            values.pop(3)
    elif change == "null":
        result["indicators"]["quote"][0]["close"][3] = None
    elif change == "offgrid":
        result["timestamp"][3] += 1
    else:
        result["indicators"]["quote"][0]["volume"][3] = 0
    parsed = result_for(payload, received)
    assert parsed["sessions"] == []
    assert code in parsed["exclusions"][0]["codes"]


def test_forming_last_snapshot_point_does_not_turn_current_session_into_complete_data():
    payload, _ = source_fixture()
    result = payload["chart"]["result"][0]
    for values in result["indicators"]["quote"][0].values():
        del values[15:]
    del result["timestamp"][15:]
    received = calendar().session_open("2026-08-03").to_pydatetime() + timedelta(minutes=74, seconds=12)
    result["timestamp"][-1] = int(received.timestamp())
    parsed = result_for(payload, received)
    assert parsed["sessions"] == []
    assert parsed["exclusions"][0]["reason"] == "SESSION_NOT_FINALIZED"
    assert "OFF_GRID_OR_MISSING_MINUTES" in parsed["exclusions"][0]["codes"]


def test_whole_missing_intervening_session_is_reported_from_observed_bounds():
    first, _ = source_fixture("2026-08-03")
    third, received = source_fixture("2026-08-05")
    a, b = first["chart"]["result"][0], third["chart"]["result"][0]
    a["timestamp"] += b["timestamp"]
    for key, values in a["indicators"]["quote"][0].items():
        values.extend(b["indicators"]["quote"][0][key])
    parsed = result_for(first, received)
    assert [item["day"] for item in parsed["sessions"]] == ["2026-08-03", "2026-08-05"]
    assert parsed["exclusions"][0]["day"] == "2026-08-04"
    assert parsed["exclusions"][0]["observed_bars"] == 0


def test_close_boundary_summary_point_is_outside_regular_start_grid():
    payload, received = source_fixture()
    result = payload["chart"]["result"][0]
    result["timestamp"].append(int(calendar().session_close("2026-08-03").timestamp()))
    for values in result["indicators"]["quote"][0].values():
        values.append(values[-1])
    parsed = result_for(payload, received)
    assert len(parsed["sessions"][0]["bars"]) == 78
    assert parsed["coverage"]["ignored_outside_regular_count"] == 1


def test_explicit_actions_are_mapped_and_preserved_without_completeness_claim():
    payload, received = source_fixture(interval="1d")
    result = payload["chart"]["result"][0]
    event = result["timestamp"][0]
    result["events"] = {
        "dividends": {str(event): dict(date=event, amount=.2)},
        "splits": {str(event): dict(date=event, numerator=2., denominator=1., splitRatio="2:1")},
    }
    parsed = result_for(payload, received)
    assert parsed["dividends"] == {"2026-08-03": .2}
    assert parsed["splits"] == {"2026-08-03": 2.}
    assert parsed["coverage"]["returned_events"] == result["events"]
    assert parsed["coverage"]["event_counts"] == {"dividends": 1, "splits": 1}
    assert parsed["runtime_eligible"] is False


@pytest.mark.parametrize("change", ["key_date", "ratio", "zero_denominator", "bool_amount", "duplicate_day", "unknown_action"])
def test_corporate_actions_cannot_be_ambiguously_or_inconsistently_mapped(change):
    payload, received = source_fixture(interval="1d")
    result = payload["chart"]["result"][0]
    event = result["timestamp"][0]
    result["events"] = {"splits": {str(event): dict(date=event, numerator=2., denominator=1., splitRatio="2:1")}}
    item = result["events"]["splits"][str(event)]
    if change == "key_date":
        item["date"] += 1
    elif change == "ratio":
        item["splitRatio"] = "3:1"
    elif change == "zero_denominator":
        item["denominator"] = 0
    elif change == "bool_amount":
        result["events"]["dividends"] = {str(event): dict(date=event, amount=True)}
    elif change == "duplicate_day":
        result["events"]["splits"][str(event + 1)] = {**item, "date": event + 1}
    else:
        result["events"]["capitalGains"] = {}
    with pytest.raises(YahooNoiseParserError):
        result_for(payload, received)


@pytest.mark.parametrize("field,value", [
    ("provider", "other"), ("schema_version", True), ("status", "error"), ("symbol", []),
    ("interval", "1m"), ("timestamp_count", True), ("timestamp_count", 1), ("first_timestamp", 1),
    ("last_timestamp", 1), ("request_sha256", "0" * 64), ("data_sha256", "0" * 64),
    ("path", "../outside.json"), ("received_at", "2026-08-03T20:10:00"),
])
def test_exact_receipt_identity_hash_counts_and_safe_content_address(field, value):
    payload, received = source_fixture()
    raw, receipt = bind(payload, received)
    receipt[field] = value
    with pytest.raises(YahooNoiseParserError):
        parse_yahoo(raw, receipt, as_of=received)


@pytest.mark.parametrize("change", ["unknown_receipt", "future_receipt", "naive_asof", "non_datetime_asof"])
def test_receipt_availability_and_schema(change):
    payload, received = source_fixture()
    raw, receipt = bind(payload, received)
    as_of = received
    if change == "unknown_receipt":
        receipt["verified"] = True
    elif change == "future_receipt":
        as_of -= timedelta(seconds=1)
    elif change == "naive_asof":
        as_of = received.replace(tzinfo=None)
    else:
        as_of = received.isoformat()
    with pytest.raises(YahooNoiseParserError):
        parse_yahoo(raw, receipt, as_of=as_of)


@pytest.mark.parametrize("change", ["currency", "zone", "granularity", "range", "duplicate", "reverse",
                                    "length", "bool_quote", "negative_volume", "bad_ohlc", "future_stamp", "bad_adjclose"])
def test_raw_structure_identity_and_numeric_contract(change):
    payload, received = source_fixture()
    result = payload["chart"]["result"][0]
    if change in {"currency", "zone", "granularity", "range"}:
        key = dict(currency="currency", zone="exchangeTimezoneName", granularity="dataGranularity", range="range")[change]
        result["meta"][key] = "WRONG"
    elif change == "duplicate":
        result["timestamp"][1] = result["timestamp"][0]
    elif change == "reverse":
        result["timestamp"].reverse()
    elif change == "length":
        result["indicators"]["quote"][0]["volume"].pop()
    elif change == "bool_quote":
        result["indicators"]["quote"][0]["close"][0] = True
    elif change == "negative_volume":
        result["indicators"]["quote"][0]["volume"][0] = -1
    elif change == "bad_ohlc":
        result["indicators"]["quote"][0]["high"][0] = 1
    elif change == "future_stamp":
        result["timestamp"][-1] = int((received + timedelta(seconds=1)).timestamp())
    else:
        result["indicators"]["adjclose"] = [{"adjclose": [1.]}]
    raw, receipt = bind(payload, received)
    # Preserve the requested interval when testing provider metadata mismatch.
    if change == "granularity":
        receipt["interval"] = "5m"
        _, good = bind(source_fixture()[0], received)
        receipt["request_sha256"] = good["request_sha256"]
    with pytest.raises(YahooNoiseParserError):
        parse_yahoo(raw, receipt, as_of=received)


@pytest.mark.parametrize("raw", [b'{"chart":{},"chart":{}}', b'{"x":NaN}', b'{"x":Infinity}',
                                 b'{"x":1e999}', b'\xff', b'[]'])
def test_strict_json_rejects_duplicate_nonfinite_and_invalid_envelopes(raw):
    payload, received = source_fixture()
    _, receipt = bind(payload, received)
    sha = hashlib.sha256(raw).hexdigest()
    receipt.update(data_sha256=sha, path="raw/" + sha + ".json")
    with pytest.raises(YahooNoiseParserError):
        parse_yahoo(raw, receipt, as_of=received)
