"""Bounded paging with in-memory HTTP fixtures only; no token or broker calls."""

import hashlib
import json
import time
from copy import deepcopy
from datetime import timedelta

import httpx
import pytest

import backend.app.toss as toss_module
from backend.app.config import Settings
from backend.app.domain import iso, timestamp
from backend.app.toss import BrokerError, TossClient

START = timestamp("2026-08-03T13:30:00+00:00")
END = START + timedelta(minutes=390)
NOW = END + timedelta(minutes=1)


def candle(minute, **changes):
    return {"timestamp": iso(START + timedelta(minutes=minute)),
            "openPrice": "100", "highPrice": "101", "lowPrice": "99", "closePrice": "100",
            "volume": "1000", **changes}


def page(minutes, next_cursor=None, **extra):
    return {"candles": [candle(i) for i in minutes], "nextBefore": next_cursor, **extra}


def fake_client(monkeypatch, pages, *, parse_delay=False, reverse_clock=False):
    requests, payloads, clock = [], [], [NOW]
    monkeypatch.setattr(toss_module, "utcnow", lambda: clock[0])

    async def no_wait(_):
        pass

    monkeypatch.setattr(toss_module.asyncio, "sleep", no_wait)

    class DelayedDecode(httpx.Response):
        def json(self):
            clock[0] += timedelta(seconds=60)
            return super().json()

    def handler(request):
        assert request.method == "GET" and request.url.path == "/api/v1/candles"
        assert "x-tossinvest-account" not in request.headers
        requests.append(request)
        clock[0] += timedelta(seconds=-1 if reverse_clock else 1)
        payload = json.dumps({"result": pages[len(requests) - 1]}, indent=2).encode()
        payloads.append(payload)
        cls = DelayedDecode if parse_delay else httpx.Response
        return cls(200, content=payload, headers={"content-type": "application/json"})

    client = TossClient(Settings(_env_file=None), httpx.MockTransport(handler))
    client._token, client._expires = "fixture-cached-token", time.monotonic() + 3600
    return client, requests, payloads, clock


@pytest.mark.parametrize("count", [200, 201, 390])
async def test_actual_page_timestamps_cover_200_201_and_390_without_invented_bars(monkeypatch, count):
    split = max(1, count - 199)
    pages = [page(range(split, count + 1), "older" if split > 1 else None)]
    if split > 1:
        pages.append(page(range(1, min(200, count) + 1)))  # Includes exact page overlap.
    client, requests, _, _ = fake_client(monkeypatch, pages)
    try:
        result = await client.candle_history("SOXL", before=iso(START + timedelta(minutes=count)),
                                             start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()
    assert len(result["bars"]) == count
    assert result["start_reached"] and result["stop_reason"] == "START_REACHED"
    assert len(requests) == (1 if count == 200 else 2)
    assert requests[0].url.params["before"] == result["before"]
    assert [b.time for b in result["bars"]] == [iso(START + timedelta(minutes=i)) for i in range(1, count + 1)]


async def test_page_limit_and_provider_exhaustion_are_distinct_partial_results(monkeypatch):
    for cursor, expected in [("older", "PAGE_LIMIT"), (None, "NO_MORE_PAGES")]:
        client, requests, _, _ = fake_client(monkeypatch, [page(range(191, 391), cursor)])
        try:
            result = await client.candle_history("SOXL", before=iso(END),
                                                 start=iso(START + timedelta(minutes=1)), max_pages=1)
        finally:
            await client.close()
        assert result["stop_reason"] == expected and not result["start_reached"]
        assert len(result["bars"]) == 200 and len(requests) == 1


async def test_provider_exclusive_cutoff_does_not_invent_the_absent_end_bar(monkeypatch):
    client, _, _, _ = fake_client(monkeypatch, [page(range(1, 200))])
    cutoff = START + timedelta(minutes=200)
    try:
        result = await client.candle_history("SOXL", before=iso(cutoff), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()
    assert result["before"] == iso(cutoff)
    assert result["start_reached"] and len(result["bars"]) == 199
    assert all(bar.time != iso(cutoff) for bar in result["bars"])


async def test_exact_duplicate_is_compared_after_utc_numeric_normalization(monkeypatch):
    duplicate = candle(200, timestamp="2026-08-03T12:50:00-04:00", closePrice=100.0)
    client, _, _, _ = fake_client(monkeypatch, [page([200], "older"),
                                               {"candles": [duplicate, candle(1)], "nextBefore": None}])
    try:
        result = await client.candle_history("SOXL", before=iso(END), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()
    assert len(result["bars"]) == 2
    assert result["bars"][-1].time == iso(START + timedelta(minutes=200))


@pytest.mark.parametrize("ordinary", [False, True])
async def test_conflicting_page_duplicate_never_silently_replaces_original(monkeypatch, ordinary):
    duplicate = candle(200, volume="1001")
    client, _, _, _ = fake_client(monkeypatch, [page([200], "older"),
                                               {"candles": [duplicate], "nextBefore": None}])
    try:
        with pytest.raises(BrokerError, match="^CANDLE_DUPLICATE_CONFLICT$"):
            if ordinary:
                await client.candles("SOXL", pages=2, before=iso(END))
            else:
                await client.candle_history("SOXL", before=iso(END), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()


@pytest.mark.parametrize("cursors", [["A", "A"], ["A", "B", "A"], [iso(END).replace("+00:00", "Z")]])
@pytest.mark.parametrize("ordinary", [False, True])
async def test_every_seen_cursor_detects_immediate_or_long_cycle(monkeypatch, cursors, ordinary):
    client, requests, _, _ = fake_client(monkeypatch, [page([], cursor) for cursor in cursors])
    try:
        with pytest.raises(BrokerError, match="^PAGINATION_STALLED$"):
            if ordinary:
                await client.candles("SOXL", pages=3, before=iso(END))
            else:
                await client.candle_history("SOXL", before=iso(END), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()
    assert len(requests) == len(cursors)


async def test_receipt_is_before_parsing_and_hashes_original_response_bytes(monkeypatch):
    client, _, payloads, clock = fake_client(monkeypatch, [page([1])], parse_delay=True)
    try:
        result = await client.candle_history("SOXL", before=iso(END), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()
    receipt = result["pages"][0]
    assert receipt["received_at"] == iso(NOW + timedelta(seconds=1))
    assert timestamp(result["completed_at"]) > timestamp(receipt["received_at"])
    assert receipt["payload_sha256"] == hashlib.sha256(payloads[0]).hexdigest()
    original_receipt = deepcopy(receipt)
    clock[0] += timedelta(hours=1)  # Processing a queued result cannot restamp its response receipt.
    assert result["pages"][0] == original_receipt


async def test_receipt_metadata_exposes_no_raw_payload_opaque_cursor_or_account_content(monkeypatch):
    private = "fixture-private-opaque-value"
    client, requests, _, _ = fake_client(monkeypatch, [page([200], private, debug=private), page([1], debug=private)])
    try:
        result = await client.candle_history("SOXL", before=iso(END), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()
    assert requests[1].url.params["before"] == private
    assert result["pages"][1]["requested_before"] is None
    assert private not in json.dumps({k: v for k, v in result.items() if k != "bars"})
    assert "fixture-cached-token" not in str(result)
    assert result["pages"][1]["cursor_sha256"] == hashlib.sha256(private.encode()).hexdigest()


@pytest.mark.parametrize("change,code", [
    ({"timestamp": iso(END + timedelta(minutes=1))}, "CANDLE_RANGE_INVALID"),
    ({"timestamp": iso(END + timedelta(days=1))}, "CANDLE_RANGE_INVALID"),
    ({"timestamp": iso(START + timedelta(minutes=1, seconds=1))}, "CANDLE_RESPONSE_INVALID"),
    ({"timestamp": "invalid"}, "CANDLE_RESPONSE_INVALID"),
    ({"symbol": "QQQ"}, "CANDLE_RESPONSE_INVALID"),
    ({"volume": "0"}, "CANDLE_RESPONSE_INVALID"),
    ({"volume": "-1"}, "CANDLE_RESPONSE_INVALID"),
    ({"volume": "NaN"}, "CANDLE_RESPONSE_INVALID"),
    ({"volume": True}, "CANDLE_RESPONSE_INVALID"),
    ({"closePrice": "Infinity"}, "CANDLE_RESPONSE_INVALID"),
    ({"highPrice": "98"}, "CANDLE_RESPONSE_INVALID"),
])
async def test_malformed_or_out_of_range_actual_candles_fail_with_fixed_code(monkeypatch, change, code):
    client, _, _, _ = fake_client(monkeypatch, [{"candles": [candle(1, **change)]}])
    try:
        with pytest.raises(BrokerError, match="^" + code + "$"):
            await client.candle_history("SOXL", before=iso(END), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()


@pytest.mark.parametrize("params", [
    {"max_pages": 0}, {"max_pages": 4}, {"max_pages": True},
    {"start": iso(END + timedelta(minutes=1))}, {"before": iso(NOW + timedelta(minutes=1))},
    {"start": "private-invalid-value"}, {"symbol": "UNSUPPORTED"},
])
async def test_invalid_bounded_request_fails_before_network_with_no_private_echo(monkeypatch, params):
    client, requests, _, _ = fake_client(monkeypatch, [])
    request = {"symbol": "SOXL", "before": iso(END), "start": iso(START + timedelta(minutes=1)), **params}
    try:
        with pytest.raises(BrokerError, match="^CANDLE_REQUEST_INVALID$"):
            await client.candle_history(**request)
    finally:
        await client.close()
    assert not requests


async def test_clock_regression_does_not_produce_falsely_ordered_receipt(monkeypatch):
    client, _, _, _ = fake_client(monkeypatch, [page([1])], reverse_clock=True)
    try:
        with pytest.raises(BrokerError, match="^CANDLE_RECEIPT_INVALID$"):
            await client.candle_history("SOXL", before=iso(END), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()


@pytest.mark.parametrize("response", [{}, {"candles": {}}, page(range(1, 202)), page([200], 123)])
async def test_invalid_page_shape_count_or_cursor_is_rejected_with_fixed_code(monkeypatch, response):
    client, _, _, _ = fake_client(monkeypatch, [response])
    try:
        with pytest.raises(BrokerError, match="^CANDLE_RESPONSE_INVALID$"):
            await client.candle_history("SOXL", before=iso(END), start=iso(START + timedelta(minutes=1)))
    finally:
        await client.close()


async def test_older_rows_are_observed_but_not_returned_outside_fixed_interval(monkeypatch):
    client, _, _, _ = fake_client(monkeypatch, [page(range(0, 21))])
    try:
        result = await client.candle_history("SOXL", before=iso(START + timedelta(minutes=20)),
                                             start=iso(START + timedelta(minutes=10)))
    finally:
        await client.close()
    assert len(result["bars"]) == 11
    assert result["pages"][0]["bar_count"] == 21
    assert result["pages"][0]["first_time"] == iso(START)
    assert result["bars"][0].time == iso(START + timedelta(minutes=10))
