"""Adversarial page-chain contracts using synthetic immutable raw captures."""
import asyncio
import hashlib
import json
from copy import deepcopy
from datetime import timedelta

import pytest

from backend.app.domain import iso, timestamp
from backend.app.market import NY, calendar
from tests.test_noise_toss_parser import candle


def page(rows, *, before, received, cursor=None, interval="1m", symbol="SOXL", include_cursor=True):
    body = {"result": {"candles": rows}}
    if include_cursor:
        body["result"]["nextBefore"] = cursor
    raw = json.dumps(body, separators=(",", ":")).encode()
    return dict(schema_version=1,
                request=dict(method="GET", origin="https://openapi.tossinvest.com", path="/api/v1/candles",
                             query=dict(symbol=symbol, interval=interval, count="200", adjusted="false", before=iso(before))),
                response=dict(status=200, received_at=iso(received), payload_sha256=hashlib.sha256(raw).hexdigest(),
                              body_size=len(raw)), raw=raw)


def change_body(capture, mutate):
    body = json.loads(capture["raw"])
    mutate(body)
    raw = json.dumps(body, separators=(",", ":")).encode()
    capture["raw"] = raw
    capture["response"].update(payload_sha256=hashlib.sha256(raw).hexdigest(), body_size=len(raw))


def full_session(day="2026-08-03"):
    opening = calendar().session_open(day).to_pydatetime()
    closing = calendar().session_close(day).to_pydatetime()
    count = int((closing - opening).total_seconds() // 60)
    stamps = [closing - timedelta(minutes=index) for index in range(count)]
    first, second = stamps[:200], stamps[199:]
    captures = [
        page([candle(at) for at in first], before=closing, received=closing + timedelta(minutes=10), cursor=iso(first[-1])),
        page([candle(at) for at in second], before=first[-1], received=closing + timedelta(minutes=11), cursor=iso(second[-1])),
    ]
    options = dict(symbol="SOXL", interval="1m", start=opening + timedelta(minutes=1), before=closing,
                   as_of=closing + timedelta(minutes=12), max_pages=128)
    return captures, options


def validate(captures, options):
    from backend.app.noise_toss_history import validate_history

    return validate_history(captures, **options)


@pytest.mark.parametrize("day", ["2026-08-03", "2026-11-27", "2026-03-09"])
def test_complete_regular_session_chain_deduplicates_inclusive_page_boundary(day):
    captures, options = full_session(day)
    before = deepcopy(captures)
    result = validate(captures, options)
    count = 210 if day == "2026-11-27" else 390
    assert result["complete"] is True and result["missing_times"] == []
    assert result["duplicate_rows"] == 1 and len(result["rows"]) == count
    assert result["rows"][0]["time"] == iso(options["start"])
    assert result["rows"][-1]["time"] == iso(options["before"])
    assert result["sessions"][0]["complete_session"] is True
    assert result["runtime_eligible"] is False
    assert captures == before


@pytest.mark.parametrize("value,accepted", [("100.0", True), ("100.000000000000000001", False)])
def test_overlap_comparison_uses_exact_decimal_semantics_before_float_normalization(value, accepted):
    captures, options = full_session()
    change_body(captures[1], lambda body: body["result"]["candles"][0].update(openPrice=value))
    if accepted:
        validate(captures, options)
    else:
        with pytest.raises(ValueError):
            validate(captures, options)


def test_revised_excluded_after_hours_overlap_is_not_hidden_by_regular_session_filtering():
    closing = calendar().session_close("2026-08-03").to_pydatetime()
    opening = calendar().session_open("2026-08-04").to_pydatetime()
    end, excluded = opening + timedelta(minutes=1), opening - timedelta(minutes=1)
    captures = [
        page([candle(end), candle(opening), candle(excluded)], before=end,
             received=end + timedelta(minutes=10), cursor=iso(excluded)),
        page([candle(excluded), candle(closing)], before=excluded,
             received=end + timedelta(minutes=11), cursor=iso(closing)),
    ]
    options = dict(symbol="SOXL", interval="1m", start=closing, before=end,
                   as_of=end + timedelta(minutes=12), max_pages=128)
    validate(captures, options)
    change_body(captures[1], lambda body: body["result"]["candles"][0].update(openPrice="100.000000000000000001"))
    with pytest.raises(ValueError):
        validate(captures, options)


@pytest.mark.parametrize("change", ["conflicting_same_day", "wrong_symbol", "wrong_interval",
                                    "count_drift", "adjusted", "receipt_regression", "chain_query_drift",
                                    "opaque_cursor", "trailing_page"])
def test_page_chain_cannot_claim_success_after_missing_or_changed_evidence(change):
    captures, options = full_session()
    if change == "conflicting_same_day":
        change_body(captures[1], lambda body: body["result"]["candles"][0].update(closePrice="101.99"))
    elif change in {"wrong_symbol", "wrong_interval", "count_drift", "adjusted", "chain_query_drift"}:
        key, value = {"wrong_symbol": ("symbol", "TQQQ"), "wrong_interval": ("interval", "1d"),
                      "count_drift": ("count", "199"), "adjusted": ("adjusted", "true"),
                      "chain_query_drift": ("before", iso(options["before"] - timedelta(minutes=300)))}[change]
        captures[1]["request"]["query"][key] = value
    elif change == "receipt_regression":
        captures[1]["response"]["received_at"] = iso(options["before"] + timedelta(minutes=9))
    elif change == "opaque_cursor":
        change_body(captures[0], lambda body: body["result"].update(nextBefore="do-not-log-this-opaque-cursor"))
    elif change == "trailing_page":
        captures.append(deepcopy(captures[-1]))
    with pytest.raises(ValueError):
        validate(captures, options)


def test_missing_terminal_cursor_is_not_evidence_even_when_requested_grid_is_present():
    closing = calendar().session_close("2026-08-03").to_pydatetime()
    capture = page([candle(closing)], before=closing, received=closing + timedelta(minutes=1), include_cursor=False)
    options = dict(symbol="SOXL", interval="1m", start=closing, before=closing,
                   as_of=closing + timedelta(minutes=2), max_pages=128)
    result = validate([capture], options)
    assert result["coverage_complete"] is True
    assert result["pagination_complete"] is False
    assert result["runtime_eligible"] is False


def test_inclusive_cursor_equal_to_request_is_valid_when_requested_window_is_already_reached():
    closing = calendar().session_close("2026-08-03").to_pydatetime()
    capture = page([candle(closing)], before=closing, received=closing + timedelta(minutes=1), cursor=iso(closing))
    options = dict(symbol="SOXL", interval="1m", start=closing, before=closing,
                   as_of=closing + timedelta(minutes=2), max_pages=128)
    result = validate([capture], options)
    assert result["coverage_complete"] is True
    assert result["pagination_complete"] is True
    assert result["stop_reason"] == "START_REACHED"


@pytest.mark.parametrize("change", ["missing_minute", "truncated"])
def test_valid_partial_evidence_does_not_claim_full_history(change):
    captures, options = full_session()
    if change == "missing_minute":
        change_body(captures[1], lambda body: body["result"]["candles"].pop(10))
    else:
        captures.pop()
    result = validate(captures, options)
    assert result["coverage_complete"] is False
    assert result["runtime_eligible"] is False
    assert result["reason"] == "HISTORY_INCOMPLETE"
    assert result["missing_times"]
    assert result["pagination_complete"] is (change == "missing_minute")


def test_same_receipt_instant_is_accepted_without_inventing_a_later_time():
    captures, options = full_session()
    captures[1]["response"]["received_at"] = captures[0]["response"]["received_at"]
    result = validate(captures, options)
    assert result["coverage_complete"] is True and result["pagination_complete"] is True


def test_empty_terminal_page_finishes_pagination_without_filling_missing_minutes():
    captures, options = full_session()
    request_before = timestamp(captures[1]["request"]["query"]["before"])
    captures[1] = page([], before=request_before,
                       received=options["before"] + timedelta(minutes=11), cursor=None)
    result = validate(captures, options)
    assert result["pagination_complete"] is True
    assert result["coverage_complete"] is False and result["missing_times"]


def test_timestamp_cursor_offset_is_bound_by_instant_and_next_request_stays_canonical_utc():
    captures, options = full_session()
    next_before = timestamp(captures[1]["request"]["query"]["before"])
    change_body(captures[0], lambda body: body["result"].update(nextBefore=next_before.astimezone(NY).isoformat()))
    result = validate(captures, options)
    assert result["coverage_complete"] is True and result["pagination_complete"] is True


def test_partial_requested_minute_window_is_not_promoted_to_complete_seed_session():
    opening = calendar().session_open("2026-08-03").to_pydatetime()
    first, last = opening + timedelta(minutes=1), opening + timedelta(minutes=2)
    capture = page([candle(last), candle(first)], before=last, received=last + timedelta(minutes=1))
    result = validate([capture], dict(symbol="SOXL", interval="1m", start=first, before=last,
                                      as_of=last + timedelta(minutes=2), max_pages=128))
    assert result["coverage_complete"] is True and result["pagination_complete"] is True
    assert result["sessions"][0]["complete_session"] is False
    assert result["sessions"][0]["requested_bars"] == 2
    assert result["sessions"][0]["expected_session_bars"] == 390


@pytest.mark.parametrize("change", ["complete", "missing_prior", "current_not_finalized"])
def test_daily_coverage_is_independent_of_terminal_cursor_and_local_midnight_dates(change):
    first_open = calendar().session_open("2026-08-03").to_pydatetime()
    last_open = calendar().session_open("2026-08-04").to_pydatetime()
    first = first_open.astimezone(NY).replace(hour=0, minute=0)
    last = last_open.astimezone(NY).replace(hour=0, minute=0)
    received = calendar().session_close("2026-08-04").to_pydatetime() + timedelta(minutes=10)
    rows = [candle(last), candle(first)]
    if change == "missing_prior":
        rows.pop()
    elif change == "current_not_finalized":
        received = last_open + timedelta(minutes=15)
    capture = page(rows, before=last, received=received, interval="1d")
    result = validate([capture], dict(symbol="SOXL", interval="1d", start=first, before=last,
                                      as_of=received, max_pages=128))
    assert result["pagination_complete"] is True
    assert result["coverage_complete"] is (change == "complete")
    if change == "complete":
        assert [row["date"] for row in result["rows"]] == ["2026-08-03", "2026-08-04"]
    else:
        assert result["missing_times"] == [iso(first if change == "missing_prior" else last)]


@pytest.mark.parametrize("change", ["stalled", "empty_with_cursor", "cursor_later_than_raw_min"])
def test_cursor_progress_cannot_be_claimed_without_older_rows(change):
    captures, options = full_session()
    boundary = timestamp(captures[1]["request"]["query"]["before"])
    if change == "stalled":
        captures[1] = page([candle(boundary)], before=boundary,
                           received=options["before"] + timedelta(minutes=11), cursor=iso(boundary))
    elif change == "empty_with_cursor":
        captures[1] = page([], before=boundary,
                           received=options["before"] + timedelta(minutes=11), cursor=iso(boundary))
    else:
        change_body(captures[0], lambda body: body["result"].update(nextBefore=iso(boundary + timedelta(minutes=1))))
    with pytest.raises(ValueError):
        validate(captures, options)


class FakeCaptureClient:
    def __init__(self, captures, clock):
        self.captures, self.clock, self.calls = captures, clock, []
        self.closed = False

    async def candle_capture(self, symbol, interval, before, count=200):
        self.calls.append(dict(symbol=symbol, interval=interval, before=before, count=count))
        capture = deepcopy(self.captures[len(self.calls) - 1])
        self.clock[0] = timestamp(capture["response"]["received_at"])
        return capture

    async def close(self):
        self.closed = True
        raise AssertionError("collector must not close its caller's client")


def collector_setup(monkeypatch):
    from backend.app import noise_toss_history as history

    captures, options = full_session()
    clock = [options["before"] + timedelta(minutes=9)]
    monkeypatch.setattr(history, "utcnow", lambda: clock[0])
    client = FakeCaptureClient(captures, clock)
    return history, client, {key: value for key, value in options.items() if key != "as_of"}


@pytest.mark.asyncio
async def test_collector_awaits_isolated_sink_before_next_read_and_never_closes_client(monkeypatch):
    history, client, options = collector_setup(monkeypatch)
    sink_calls = []

    async def sink(capture):
        sink_calls.append(len(client.calls))
        assert len(client.calls) == len(sink_calls)
        capture["request"]["query"]["symbol"] = "TQQQ"
        capture["raw"] = b"mutated callback copy"
        await asyncio.sleep(0)
        assert len(client.calls) == len(sink_calls)

    result = await history.collect_history(client, **options, on_capture=sink)
    assert sink_calls == [1, 2]
    assert len(client.calls) == 2 and client.closed is False
    assert result["report"]["coverage_complete"] is True
    assert result["report"]["pagination_complete"] is True
    assert result["captures"] == client.captures
    assert all(call["count"] == 200 for call in client.calls)
    assert client.calls[1]["before"] == client.captures[1]["request"]["query"]["before"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_collector_sink_failure_stops_next_request_without_returning_partial_success(monkeypatch, cancel):
    history, client, options = collector_setup(monkeypatch)

    async def sink(capture):
        if cancel:
            raise asyncio.CancelledError
        raise RuntimeError("synthetic sink failed")

    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await history.collect_history(client, **options, on_capture=sink)
    assert len(client.calls) == 1 and client.closed is False


@pytest.mark.asyncio
async def test_invalid_first_page_is_preserved_before_additional_network_read_is_blocked(monkeypatch):
    history, client, options = collector_setup(monkeypatch)
    client.captures[0]["request"]["query"]["count"] = "199"
    sink_calls = []

    async def sink(capture):
        sink_calls.append(capture)

    with pytest.raises(ValueError):
        await history.collect_history(client, **options, on_capture=sink)
    assert len(client.calls) == 1 and client.closed is False and sink_calls == [client.captures[0]]
