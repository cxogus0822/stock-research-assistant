"""Public-only HTTP collection, bounded streams and persistence sequencing."""
import asyncio
import json
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest

from backend.app import noise_actions_collection as collect
from tests.test_noise_target_actions import DAY, nyse_pages, row


class TrackedTransport(httpx.MockTransport):
    closed = False

    async def aclose(self):
        self.closed = True
        await super().aclose()


def setup(monkeypatch, *, multiple=False, alter=None):
    pages = nyse_pages([row(index) for index in range(1, 22)] if multiple else [])
    clock = [collect.actions._time(pages[0][1]["received_at"])]
    monkeypatch.setattr(collect, "utcnow", lambda: clock[0])
    requests, derived = [], []
    expected = [*pages, *([pages[0]] if multiple else []),
                (b'{"synthetic":"yahoo"}', {"request_url": collect.YAHOO_URL}),
                (b'<html>Synthetic issuer</html>', {"request_url": collect.ISSUER_URL})]

    def handler(request):
        index = len(requests)
        requests.append(request)
        assert request.method == "GET"
        assert request.headers["accept-encoding"] == "identity"
        assert not any(key in request.headers for key in ("authorization", "cookie", "x-tossinvest-account"))
        assert str(request.url) == expected[index][1]["request_url"]
        clock[0] += timedelta(seconds=1)
        headers = {"date": format_datetime(clock[0], usegmt=True), "age": "0",
                   "content-type": "text/html" if request.url.host == "flo.uri.sh" else "application/json",
                   "set-cookie": "do_not_forward=1; Path=/"}
        response = httpx.Response(200, headers=headers, content=expected[index][0])
        return alter(index, request, response, clock) if alter else response

    def derive(*args, **kwargs):
        derived.append((args, kwargs))
        return {"usable_for_paper_context": False, "synthetic_transport_contract": True}

    monkeypatch.setattr(collect.actions, "derive_target_actions", derive, raising=False)
    return TrackedTransport(handler), requests, derived, expected, clock


@pytest.mark.parametrize("multiple", [False, True])
async def test_public_gets_await_sink_preserve_bytes_and_close_owned_client(monkeypatch, multiple):
    transport, requests, derived, expected, _ = setup(monkeypatch, multiple=multiple)
    saved = []

    async def sink(item):
        assert len(requests) == len(saved) + 1
        await asyncio.sleep(0)
        saved.append(item["raw"])
        item["receipt"]["received_at"] = "mutated-copy"

    result = await collect.collect_target_actions(day=DAY, on_capture=sink, transport=transport)
    assert transport.closed
    assert saved == [pair[0] for pair in expected]
    assert len(requests) == (5 if multiple else 3)
    assert len(derived) == 1
    args, kwargs = derived[0]
    assert len(args[0]) == (2 if multiple else 1)
    assert (kwargs["nyse_recheck"] is not None) is multiple
    assert all(record[1]["received_at"] != "mutated-copy" for record in args[0])
    assert result["total_body_bytes"] == sum(len(raw) for raw in saved)
    assert result["runtime_activated"] is False
    assert result["report"]["usable_for_paper_context"] is False


@pytest.mark.parametrize("status", [302, 401, 429, 500])
async def test_http_failure_is_not_retried_or_followed(monkeypatch, status):
    def alter(index, request, response, clock):
        return httpx.Response(status, headers={"location": "https://unreviewed.invalid/"})

    transport, requests, derived, _, _ = setup(monkeypatch, alter=alter)
    with pytest.raises(collect.ActionsCollectionError, match="_HTTP$"):
        await collect.collect_target_actions(day=DAY, transport=transport)
    assert len(requests) == 1 and not derived and transport.closed


@pytest.mark.parametrize("failure", [OSError("disk full"), asyncio.CancelledError()])
async def test_sink_failure_or_cancellation_stops_before_next_request(monkeypatch, failure):
    transport, requests, derived, _, _ = setup(monkeypatch)

    async def sink(item):
        raise failure

    with pytest.raises(type(failure)):
        await collect.collect_target_actions(day=DAY, transport=transport, on_capture=sink)
    assert len(requests) == 1 and not derived and transport.closed


@pytest.mark.parametrize("count", [True, -1, 1001, "1"])
async def test_invalid_page_budget_stops_before_any_later_source(monkeypatch, count):
    def alter(index, request, response, clock):
        value = json.loads(response.content)
        value["count"] = count
        return httpx.Response(200, headers=response.headers, json=value)

    transport, requests, derived, _, _ = setup(monkeypatch, alter=alter)
    with pytest.raises(collect.ActionsCollectionError, match="_PAGE_LIMIT$"):
        await collect.collect_target_actions(day=DAY, transport=transport)
    assert len(requests) == 1 and not derived and transport.closed


@pytest.mark.parametrize("change", ["action", "count_type"])
async def test_changed_first_page_aborts_before_yahoo_or_issuer(monkeypatch, change):
    def alter(index, request, response, clock):
        if index != 2:
            return response
        value = json.loads(response.content)
        if change == "action":
            value["results"][0]["action_type"] = "Changed action"
        else:
            value["count"] = float(value["count"])
        return httpx.Response(200, headers=response.headers, json=value)

    transport, requests, derived, _, _ = setup(monkeypatch, multiple=True, alter=alter)
    with pytest.raises(collect.ActionsCollectionError, match="_NYSE_CHANGED_DURING_COLLECTION$"):
        await collect.collect_target_actions(day=DAY, transport=transport)
    assert len(requests) == 3 and not derived and transport.closed


async def test_stream_exceeding_limit_is_stopped_before_sink(monkeypatch):
    consumed, saved = [], []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for number in range(5):
                consumed.append(number)
                yield b"x" * 8

    def alter(index, request, response, clock):
        return httpx.Response(200, headers=response.headers, stream=Body())

    transport, requests, derived, _, _ = setup(monkeypatch, alter=alter)
    monkeypatch.setattr(collect.actions, "MAX_BYTES", 10)

    async def sink(item):
        saved.append(item)

    with pytest.raises(collect.ActionsCollectionError, match="_SIZE$"):
        await collect.collect_target_actions(day=DAY, transport=transport, on_capture=sink)
    assert consumed == [0, 1] and not saved and not derived
    assert len(requests) == 1 and transport.closed


async def test_compressed_response_is_rejected_before_body_decompression(monkeypatch):
    consumed = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            consumed.append(True)
            yield b"not-even-read"

    def alter(index, request, response, clock):
        return httpx.Response(200, headers={**response.headers, "content-encoding": "gzip"}, stream=Body())

    transport, requests, derived, _, _ = setup(monkeypatch, alter=alter)
    with pytest.raises(collect.ActionsCollectionError, match="_ENCODING$"):
        await collect.collect_target_actions(day=DAY, transport=transport)
    assert not consumed and not derived and len(requests) == 1 and transport.closed


@pytest.mark.parametrize("arguments", [{"symbol": "TQQQ"}, {"day": "2026-09-20"}, {"on_capture": 4}])
async def test_invalid_request_preflight_never_opens_network(monkeypatch, arguments):
    transport, requests, _, _, _ = setup(monkeypatch)
    with pytest.raises(ValueError):
        await collect.collect_target_actions(**{"day": DAY, "transport": transport, **arguments})
    assert not requests


@pytest.mark.parametrize("shift", [-2, 61])
async def test_clock_regression_or_collection_deadline_rejects_result(monkeypatch, shift):
    def alter(index, request, response, clock):
        if index == 0:
            clock[0] += timedelta(seconds=shift)
        return response

    transport, requests, derived, _, _ = setup(monkeypatch, alter=alter)
    with pytest.raises(collect.ActionsCollectionError, match="_CLOCK$"):
        await collect.collect_target_actions(day=DAY, transport=transport)
    assert not derived and transport.closed


async def test_cli_run_keeps_every_original_and_verifies_completed_pointer(tmp_path, monkeypatch):
    from backend.app.research_runs import latest_run
    from scripts.collect_noise_actions import collect_run

    transport, _, _, expected, _ = setup(monkeypatch, multiple=True)
    path, result = await collect_run(tmp_path / "observations", day=DAY, transport=transport)
    verified, manifest = latest_run(tmp_path / "observations")
    assert verified == path and manifest["status"] == "COMPLETE"
    saved = json.loads((path / "result.json").read_bytes())
    assert saved["report"] == result["report"]
    assert len(saved["captures"]) == 5
    for item, (raw, _) in zip(saved["captures"], expected, strict=True):
        assert (path / item["body"]).read_bytes() == raw
        assert json.loads((path / item["receipt"]).read_bytes())["body_size"] == len(raw)


async def test_failed_cli_run_keeps_prior_completed_result_and_received_raw(tmp_path, monkeypatch):
    from backend.app.research_runs import latest_run
    from scripts.collect_noise_actions import collect_run

    root = tmp_path / "observations"
    transport, _, _, _, _ = setup(monkeypatch)
    first, _ = await collect_run(root, day=DAY, transport=transport)
    original_pointer = (root / "latest.json").read_bytes()

    def alter(index, request, response, clock):
        return httpx.Response(503) if index == 1 else response

    transport, requests, _, expected, _ = setup(monkeypatch, alter=alter)
    with pytest.raises(collect.ActionsCollectionError):
        await collect_run(root, day=DAY, transport=transport)
    assert len(requests) == 2 and transport.closed
    assert (root / "latest.json").read_bytes() == original_pointer
    assert latest_run(root)[0] == first
    failed = next(path for path in (root / "runs").iterdir() if path != first)
    failure = json.loads((failed / "failure.json").read_bytes())
    assert failure["capture_count"] == 1
    assert (failed / failure["captures"][0]["body"]).read_bytes() == expected[0][0]
    assert not (failed / "manifest.json").exists()


async def test_actual_parser_pipeline_rederives_saved_http_bodies_and_expires(tmp_path, monkeypatch):
    from backend.app.domain import timestamp
    from scripts.collect_noise_actions import collect_run
    from tests.test_noise_target_actions_merge import case

    values = case()
    captures = [values["nyse_pages"][0], values["yahoo_capture"], values["issuer_capture"]]
    clock = [timestamp(captures[0][1]["received_at"])]
    monkeypatch.setattr(collect, "utcnow", lambda: clock[0])
    requests = []

    def handler(request):
        raw, metadata = captures[len(requests)]
        requests.append(request)
        assert request.method == "GET" and str(request.url) == metadata["request_url"]
        clock[0] += timedelta(seconds=1)
        return httpx.Response(200, content=raw, headers={"content-type": metadata["content_type"],
            "date": format_datetime(clock[0], usegmt=True), "age": "0"})

    transport = TrackedTransport(handler)
    path, result = await collect_run(tmp_path / "observations", day=values["day"], transport=transport)
    assert transport.closed and len(requests) == 3
    assert result["report"]["usable_for_paper_context"] is True
    saved = json.loads((path / "result.json").read_bytes())
    original = [(path.joinpath(item["body"]).read_bytes(),
                 json.loads(path.joinpath(item["receipt"]).read_bytes())) for item in saved["captures"]]
    rederived = collect.actions.derive_target_actions([original[0]], original[1], original[2],
        day=values["day"], as_of=clock[0])
    assert rederived == result["report"]
    expired = collect.actions.derive_target_actions([original[0]], original[1], original[2],
        day=values["day"], as_of=clock[0] + timedelta(minutes=16))
    assert expired["usable_for_paper_context"] is False
    assert expired["entry_authorized"] is False
