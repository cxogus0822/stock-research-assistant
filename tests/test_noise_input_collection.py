"""Actual collectors and immutable publishers, only synthetic HTTP/owned fake ports."""
import asyncio
import json
from copy import deepcopy
from datetime import timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from backend.app import (
    broker_coordination,
    broker_http,
    broker_runtime,
    noise_actions_collection,
    noise_toss_history,
    toss,
)
from backend.app import noise_input_collection as module
from backend.app.config import Settings
from backend.app.domain import iso
from backend.app.market import NY, calendar
from backend.app.noise_actions_archive import load_actions
from backend.app.noise_toss_archive import load_toss_history
from backend.app.paper_broker_transport import PaperBrokerTransport
from backend.app.paper_noise_inputs import load_inputs
from backend.app.research_runs import ResearchRun
from tests.test_noise_target_actions_merge import case as actions_case
from tests.test_noise_toss_history_contract import change_body, full_session, page
from tests.test_noise_toss_parser import candle
from tests.test_paper_noise_inputs import source_case as source_case

pytestmark = pytest.mark.asyncio


def runs(output):
    return sorted((output / "runs").iterdir())


def saved_captures(output):
    result = []
    for folder in runs(output):
        result.extend(sorted((folder / "captures").glob("*.body")) if (folder / "captures").exists() else [])
    return result


def clock_at(monkeypatch, value):
    clock = [value.astimezone(timezone.utc)]
    for target in (module, noise_toss_history, noise_actions_collection, toss):
        monkeypatch.setattr(target, "utcnow", lambda: clock[0])
    monkeypatch.setattr(broker_coordination, "datetime", SimpleNamespace(now=lambda zone: clock[0].astimezone(zone)))
    return clock


@pytest.fixture
def shared(tmp_path, monkeypatch):
    class FakePort:
        def __init__(self):
            self.address = None
        def bind(self, address):
            self.address = address
        def getsockname(self):
            return self.address
        def close(self):
            self.address = None
    monkeypatch.setattr(broker_runtime, "socket", SimpleNamespace(socket=FakePort))
    monkeypatch.setattr(broker_http, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(broker_http, "GROUP_INTERVALS", dict.fromkeys(broker_http.GROUP_INTERVALS, 0))
    config = Settings(_env_file=None, dry_run=True, data_source="toss", toss_client_id="synthetic-id",
                      toss_client_secret="synthetic-secret", toss_account_seq="never-record-this-account")
    return broker_runtime.BrokerRuntime(tmp_path / "coordinator", config), config


def seed_http(source_case, output, clock, *, fail_at=None, cancel_at=None, mutate=None):
    captures = deepcopy(source_case["captures"])
    previous = source_case["days"][-1]
    midnight = calendar().session_open(previous).to_pydatetime().astimezone(NY).replace(hour=0, minute=0)
    captures.append(page([candle(midnight)], before=midnight, received=clock[0], interval="1d"))
    requests, tokens = [], []
    def handler(request):
        if request.url.path == "/oauth2/token":
            tokens.append(request)
            return httpx.Response(200, json={"access_token": "synthetic-access-token", "expires_in": 3600})
        index = len(requests)
        # Every acknowledged raw page/receipt exists before the next broker GET.
        assert len(saved_captures(output)) == index
        requests.append(request)
        assert request.method == "GET" and request.url.path == "/api/v1/candles"
        assert dict(request.url.params) == captures[index]["request"]["query"]
        assert "x-tossinvest-account" not in request.headers
        clock[0] += timedelta(seconds=1)
        if index == cancel_at:
            raise asyncio.CancelledError
        if index == fail_at:
            return httpx.Response(400, json={"error": "synthetic"})
        raw = captures[index]["raw"]
        if mutate:
            raw = mutate(index, captures[index])
        return httpx.Response(200, content=raw)
    return httpx.MockTransport(handler), requests, tokens, captures


async def test_full_seed_real_shared_reads_reopens_explicit_ids_and_never_closes_borrower(source_case, tmp_path, monkeypatch, shared):
    output = tmp_path / "observations"
    clock = clock_at(monkeypatch, source_case["received"])
    transport, requests, tokens, expected = seed_http(source_case, output, clock)
    runtime, config = shared
    async with runtime:
        async with runtime.session(config, priority="background", read_only=True,
                                   transport=PaperBrokerTransport(transport)) as client:
            path, result = await module.collect_seed_history(client, day=source_case["options"]["day"],
                output=output, history_base=tmp_path / "histories")
            assert not client.http.is_closed
    assert len(tokens) == 1 and len(requests) == len(expected) == result["capture_count"]
    assert result["complete"] is True and result["runtime_activated"] is False
    assert [body.read_bytes() for body in saved_captures(output)] == [capture["raw"] for capture in expected]
    for kind, interval in (("intraday", "1m"), ("daily", "1d")):
        archive = load_toss_history(tmp_path / "histories", result[kind + "_id"], as_of=clock[0])
        assert archive.report()["interval"] == interval and archive.report()["complete"] is True
        assert archive.report()["as_of"] == result["collected_at"][kind]
    all_bytes = b"".join(file.read_bytes() for file in path.rglob("*") if file.is_file() and "code" not in file.parts)
    assert b"synthetic-access-token" not in all_bytes and b"never-record-this-account" not in all_bytes
    assert len(result["sessions"]) == 14


@pytest.mark.parametrize("failure", ["http", "cancel", "semantic", "sink", "limit", "revoked"])
async def test_seed_failure_preserves_returned_pages_and_stops_without_success(source_case, tmp_path, monkeypatch, shared, failure):
    output = tmp_path / "observations"
    clock = clock_at(monkeypatch, source_case["received"])
    def mutate(index, capture):
        if failure == "semantic" and index == 1:
            copied = deepcopy(capture)
            change_body(copied, lambda body: body["result"]["candles"][0].update(volume="-1"))
            return copied["raw"]
        return capture["raw"]
    transport, requests, _, _ = seed_http(source_case, output, clock,
        fail_at=1 if failure == "http" else None, cancel_at=1 if failure == "cancel" else None, mutate=mutate)
    if failure == "sink":
        original = ResearchRun.write_json
        def broken(self, name, value):
            if name.endswith(".receipt.json"):
                raise OSError("synthetic-disk-full")
            return original(self, name, value)
        monkeypatch.setattr(ResearchRun, "write_json", broken)
    runtime, config = shared
    async with runtime:
        async with runtime.session(config, priority="background", read_only=True,
                                   transport=PaperBrokerTransport(transport)) as client:
            if failure == "revoked":
                original = module._Observation.candle
                async def revoke(self, capture):
                    await original(self, capture)
                    client.http._mounts["changed"] = None
                monkeypatch.setattr(module._Observation, "candle", revoke)
            with pytest.raises((ValueError, RuntimeError, OSError, asyncio.CancelledError)):
                await module.collect_seed_history(client, day=source_case["options"]["day"], output=output,
                    history_base=tmp_path / "histories", max_pages=1 if failure == "limit" else 128)
            if failure == "revoked":
                client.http._mounts.clear()
            assert not client.http.is_closed
    folder = runs(output)[0]
    assert not (folder / "manifest.json").exists() and not (output / "latest.json").exists()
    assert len(requests) == (2 if failure in {"http", "cancel", "semantic"} else 1)
    assert len(saved_captures(output)) == (2 if failure == "semantic" else 1)
    metadata = json.loads((folder / "failure.json").read_bytes())
    assert metadata["returned_capture_only"] is True
    if failure == "limit":
        archived = load_toss_history(tmp_path / "histories", metadata["archives"]["intraday_id"], as_of=clock[0])
        assert archived.report()["complete"] is False
    else:
        assert not (tmp_path / "histories").exists()


@pytest.mark.parametrize("change", ["client", "legacy", "bad_day", "unfinished", "page_bool"])
async def test_seed_invalid_preflight_has_no_request_or_observation(tmp_path, monkeypatch, change):
    day = "2026-10-26"
    now = calendar().session_open(day).to_pydatetime()
    if change == "unfinished":
        now = calendar().session_close("2026-10-23").to_pydatetime() - timedelta(seconds=1)
    clock_at(monkeypatch, now)
    calls = []
    def handler(request):
        calls.append(request)
        pytest.fail("Preflight attempted auth/network")
    client = (toss.TossClient(Settings(_env_file=None, dry_run=True, data_source="toss"), transport=httpx.MockTransport(handler))
              if change == "legacy" else object())
    try:
        with pytest.raises(ValueError):
            await module.collect_seed_history(client, day="2026-10-25" if change == "bad_day" else day,
                output=tmp_path / "observations", history_base=tmp_path / "history",
                max_pages=True if change == "page_bool" else 128)
    finally:
        if change == "legacy":
            await client.close()
    assert not calls and not (tmp_path / "observations").exists()


def public_http(source_case, output, clock, *, fail_at=None, cancel_at=None, alter=None):
    values = actions_case(source_case["options"]["day"])
    pairs = [values["nyse_pages"][0], values["yahoo_capture"], values["issuer_capture"]]
    requests = []
    def handler(request):
        index = len(requests)
        assert len(saved_captures(output)) == index
        requests.append(request)
        assert request.method == "GET" and str(request.url) == pairs[index][1]["request_url"]
        assert not any(key in request.headers for key in ("authorization", "cookie", "x-tossinvest-account"))
        clock[0] += timedelta(seconds=1)
        if cancel_at == index:
            raise asyncio.CancelledError
        if fail_at == index:
            return httpx.Response(500)
        raw = pairs[index][0]
        if alter:
            raw = alter(index, raw)
        return httpx.Response(200, content=raw, headers={"date": format_datetime(clock[0], usegmt=True),
            "age": "0", "content-type": "text/html" if index == 2 else "application/json"})
    return httpx.MockTransport(handler), requests, pairs


def daily_args(source_case, tmp_path):
    spec = source_case["options"]
    return dict(intraday_id=spec["intraday_id"], daily_id=spec["daily_id"], day=spec["day"],
        output=tmp_path / "observations", history_base=spec["history_base"], actions_base=tmp_path / "actions",
        inputs_base=tmp_path / "inputs")


async def test_prepare_reuses_exact_seed_and_fresh_public_captures_without_broker(source_case, tmp_path, monkeypatch):
    kwargs = daily_args(source_case, tmp_path)
    clock = clock_at(monkeypatch, source_case["options"]["as_of"])
    transport, requests, pairs = public_http(source_case, kwargs["output"], clock)
    # A corrupt latest file is irrelevant: only the explicit content IDs are loaded.
    (tmp_path / "latest.json").write_text('{"intraday_id":"wrong"}')
    path, result = await module.prepare_daily_inputs(**kwargs, transport=transport)
    assert len(requests) == 3 and [p.read_bytes() for p in saved_captures(kwargs["output"])] == [v[0] for v in pairs]
    bundle = load_inputs(kwargs["inputs_base"], result["inputs_id"], history_base=kwargs["history_base"],
        actions_base=kwargs["actions_base"], as_of=clock[0])
    assert bundle.context().sha256 == result["context_sha256"]
    assert bundle.descriptor()["intraday_archive_id"] == kwargs["intraday_id"]
    assert bundle.descriptor()["daily_archive_id"] == kwargs["daily_id"]
    actions = load_actions(kwargs["actions_base"], result["actions_id"], as_of=clock[0])
    assert actions.report()["as_of"] == iso(clock[0]) == result["evaluated_at"]
    assert result["all_actions_complete"] is False and result["runtime_activated"] is False
    assert (path / "manifest.json").is_file()


@pytest.mark.parametrize("change", ["missing", "swap", "wrong_previous", "before_window", "after_close"])
async def test_prepare_invalid_seed_or_window_stops_before_public_get(source_case, tmp_path, monkeypatch, change):
    kwargs = daily_args(source_case, tmp_path)
    now = source_case["options"]["as_of"]
    if change == "missing":
        kwargs["intraday_id"] = "0" * 64
    elif change == "swap":
        kwargs["intraday_id"], kwargs["daily_id"] = kwargs["daily_id"], kwargs["intraday_id"]
    elif change == "wrong_previous":
        kwargs["day"] = "2026-10-27"
        now = calendar().session_open(kwargs["day"]).to_pydatetime() + timedelta(minutes=30)
    elif change == "before_window":
        now = calendar().session_open(kwargs["day"]).to_pydatetime() + timedelta(minutes=14)
    else:
        now = calendar().session_close(kwargs["day"]).to_pydatetime()
    clock_at(monkeypatch, now)
    def forbidden(request):
        pytest.fail("Invalid selected histories triggered public network")
    with pytest.raises(ValueError):
        await module.prepare_daily_inputs(**kwargs, transport=httpx.MockTransport(forbidden))
    assert not kwargs["actions_base"].exists() and not kwargs["inputs_base"].exists()


@pytest.mark.parametrize("failure", ["http", "cancel", "sink", "unusable", "action_publish", "input_publish", "commit"])
async def test_prepare_failure_keeps_received_evidence_without_completed_observation(source_case, tmp_path, monkeypatch, failure):
    kwargs = daily_args(source_case, tmp_path)
    clock = clock_at(monkeypatch, source_case["options"]["as_of"])
    def alter(index, raw):
        if failure == "unusable" and index == 1:
            body = json.loads(raw)
            body["chart"]["result"][0]["meta"]["regularMarketTime"] -= 3600
            return json.dumps(body).encode()
        return raw
    transport, requests, _ = public_http(source_case, kwargs["output"], clock,
        fail_at=1 if failure == "http" else None, cancel_at=1 if failure == "cancel" else None, alter=alter)
    def broken(*args, **kw):
        raise OSError("synthetic-save-failed")
    if failure == "sink":
        original_write = ResearchRun.write_json
        def broken_receipt(self, name, value):
            if name.endswith(".receipt.json"):
                raise OSError("synthetic-receipt-disk-full")
            return original_write(self, name, value)
        monkeypatch.setattr(ResearchRun, "write_json", broken_receipt)
    elif failure == "action_publish":
        monkeypatch.setattr(module, "publish_actions", broken)
    elif failure == "input_publish":
        monkeypatch.setattr(module.inputs, "publish_inputs", broken)
    elif failure == "commit":
        monkeypatch.setattr(ResearchRun, "commit", broken)
    with pytest.raises((ValueError, OSError, asyncio.CancelledError)):
        await module.prepare_daily_inputs(**kwargs, transport=transport)
    folder = runs(kwargs["output"])[0]
    assert len(saved_captures(kwargs["output"])) == (1 if failure in {"http", "cancel", "sink"} else 3)
    assert len(requests) == (1 if failure == "sink" else 2 if failure in {"http", "cancel"} else 3)
    assert not (folder / "manifest.json").exists() and not (kwargs["output"] / "latest.json").exists()
    metadata = json.loads((folder / "failure.json").read_bytes())
    if failure in {"unusable", "input_publish", "commit"}:
        assert "actions_id" in metadata["archives"]
    if failure == "commit":
        assert "inputs_id" in metadata["archives"]
    else:
        assert not kwargs["inputs_base"].exists()


async def test_semantic_invalid_returned_page_reaches_sink_before_rejection(monkeypatch):
    captures, options = full_session()
    clock_at(monkeypatch, options["as_of"] - timedelta(minutes=2))
    change_body(captures[0], lambda body: body["result"]["candles"][0].update(volume="-1"))
    saved, calls = [], []
    class Client:
        async def candle_capture(self, *args, **kwargs):
            calls.append(1)
            return captures[0]
    async def sink(capture):
        saved.append(deepcopy(capture))
        capture["raw"] = b"caller-mutation-must-not-fix-parser"
    with pytest.raises(ValueError):
        await noise_toss_history.collect_history(Client(), on_capture=sink,
            **{key: value for key, value in options.items() if key != "as_of"})
    assert len(calls) == 1 and saved == [captures[0]]
