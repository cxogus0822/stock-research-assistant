"""Real shared PAPER boundaries, synthetic HTTP only, no production sockets."""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from backend.app import broker_coordination, broker_http, broker_runtime, research_runs, toss
from backend.app import paper_reference_fx as module
from backend.app.config import Settings
from backend.app.paper_broker_transport import PaperBrokerTransport

pytestmark = pytest.mark.asyncio


@pytest.fixture
def clock(monkeypatch):
    value = [datetime(2026, 10, 27, 1, 0, 5, tzinfo=timezone.utc)]
    monkeypatch.setattr(module, "utcnow", lambda: value[0])
    monkeypatch.setattr(research_runs, "_now", lambda: value[0].isoformat())
    monkeypatch.setattr(broker_coordination, "datetime", SimpleNamespace(now=lambda zone: value[0].astimezone(zone)))
    return value


@pytest.fixture
def shared(tmp_path, monkeypatch):
    class FakePort:
        def bind(self, address):
            self.address = address
        def getsockname(self):
            return self.address
        def close(self):
            pass
    monkeypatch.setattr(broker_runtime, "socket", SimpleNamespace(socket=FakePort))
    monkeypatch.setattr(broker_http, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(broker_http, "GROUP_INTERVALS", dict.fromkeys(broker_http.GROUP_INTERVALS, 0))
    config = Settings(_env_file=None, dry_run=True, data_source="toss", toss_client_id="synthetic-id",
                      toss_client_secret="synthetic-secret", toss_account_seq="private-account-never-write")
    return broker_runtime.BrokerRuntime(tmp_path / "coordinator", config), config


def body():
    return {"result": {"baseCurrency": "USD", "quoteCurrency": "KRW", "rate": "1380.5",
        "midRate": "1375", "basisPoint": "40", "rateChangeType": "UP",
        "validFrom": "2026-10-27T01:00:00+00:00", "validUntil": "2026-10-27T01:01:00+00:00"}}


def transport(clock, *, raw=None, status=200, headers=None, cancel=False, before=None):
    calls = []
    def handler(request):
        calls.append((request.method, str(request.url)))
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "private-synthetic-token", "expires_in": 3600})
        assert request.method == "GET" and str(request.url) == module.URL
        assert "x-tossinvest-account" not in request.headers
        if before:
            before()
        clock[0] += timedelta(seconds=1)
        if cancel:
            raise asyncio.CancelledError
        return httpx.Response(status, content=json.dumps(body()).encode() if raw is None else raw,
            headers={"content-type": "application/json", "set-cookie": "private-cookie", **(headers or {})})
    return httpx.MockTransport(handler), calls


async def collect(shared, clock, output, **options):
    runtime, config = shared
    http, calls = transport(clock, **options)
    async with runtime:
        async with runtime.session(config, priority="background", read_only=True,
                                   transport=PaperBrokerTransport(http)) as client:
            result = await module.collect_reference_fx(client, output=output)
            assert not client.http.is_closed
    return result, calls


async def test_reference_roundtrip_uses_display_rate_and_explicit_historical_cutoff(shared, clock, tmp_path):
    (path, result), calls = await collect(shared, clock, tmp_path / "fx")
    assert calls == [("POST", "https://openapi.tossinvest.com/oauth2/token"), ("GET", module.URL)]
    assert result["reference_fx"] == "1380.5" and result["mid_rate"] == "1375"
    assert result["initial_usd"] == "724.37"
    assert result["actual_conversion"] is False and result["performance_evidence"] is False
    assert result["fx_as_of"] == clock[0].isoformat() and result["reference_is_current"] is True
    assert module.load_reference_fx(path, as_of=clock[0]) == result
    # No latest selection: its absence or tampering is irrelevant to this explicit run.
    (tmp_path / "fx/latest.json").write_text("not valid json")
    old = module.load_reference_fx(path, as_of=clock[0] + timedelta(days=1))
    assert old["reference_is_current"] is False
    for field in ("reference_fx", "fx_as_of", "fx_source", "initial_usd", "valid_until"):
        assert old[field] == result[field]
    with pytest.raises(module.PaperReferenceFXError, match="FUTURE_OBSERVATION"):
        module.load_reference_fx(path, as_of=clock[0] - timedelta(seconds=1))
    saved = b"".join(file.read_bytes() for file in path.rglob("*") if file.is_file() and "code" not in file.parts)
    for secret in (b"private-synthetic-token", b"synthetic-secret", b"private-account-never-write", b"private-cookie"):
        assert secret not in saved
    for item in (tmp_path / "fx").rglob("*"):
        assert item.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("change", ["currency", "reversed", "naive", "future", "expired", "wrong_mid", "zero",
    "bool", "nan_string", "exponent", "long", "direction", "missing", "error", "numeric_infinity"])
async def test_semantic_failures_preserve_body_and_receipt_without_committing(shared, clock, tmp_path, change):
    value = body()
    item = value["result"]
    if change == "currency":
        item["baseCurrency"], item["quoteCurrency"] = "KRW", "USD"
    elif change == "reversed":
        item["validFrom"], item["validUntil"] = item["validUntil"], item["validFrom"]
    elif change == "naive":
        item["validFrom"] = "2026-10-27T01:00:00"
    elif change == "future":
        item["validFrom"] = "2026-10-27T01:00:07Z"
    elif change == "expired":
        item["validUntil"] = "2026-10-27T01:00:06Z"
    elif change == "wrong_mid":
        item["midRate"] = "-1"
    elif change in {"zero", "bool", "nan_string", "exponent", "long"}:
        item["rate"] = {"zero": "0", "bool": True, "nan_string": "NaN", "exponent": "1e3", "long": "1" * 31}[change]
    elif change == "direction":
        item["rateChangeType"] = "UNRECOGNIZED"
    elif change == "missing":
        del item["rate"]
    elif change == "error":
        value["error"] = "secret-provider-detail"
    else:
        value["irrelevant"] = float("inf")
    raw = json.dumps(value).encode()
    with pytest.raises(module.PaperReferenceFXError):
        await collect(shared, clock, tmp_path / "fx", raw=raw)
    path = next((tmp_path / "fx/runs").iterdir())
    assert (path / "capture.body").read_bytes() == raw
    assert (path / "capture.receipt.json").exists()
    assert not (path / "manifest.json").exists() and not (tmp_path / "fx/latest.json").exists()
    assert "secret-provider-detail" not in (path / "failure.json").read_text()


@pytest.mark.parametrize("raw,status,headers", [
    (b'{"result":{},"result":{}}', 200, {}), (b"bad-json", 200, {}),
    (b"private-error-body", 500, {}), (b"redirect-body", 302, {"location": "https://example.invalid"}),
    (b"a" * (module.MAX_BODY + 1), 200, {}), (b"{}", 200, {"content-type": "text/html"}),
])
async def test_returned_error_bodies_are_saved_before_validation(shared, clock, tmp_path, raw, status, headers):
    with pytest.raises(module.PaperReferenceFXError):
        await collect(shared, clock, tmp_path / "fx", raw=raw, status=status, headers=headers)
    path = next((tmp_path / "fx/runs").iterdir())
    assert (path / "capture.body").read_bytes() == raw
    assert not (path / "manifest.json").exists()


async def test_cancellation_keeps_incomplete_observation_and_borrowed_client_open(shared, clock, tmp_path):
    runtime, config = shared
    http, calls = transport(clock, cancel=True)
    async with runtime:
        async with runtime.session(config, priority="background", read_only=True, transport=PaperBrokerTransport(http)) as client:
            with pytest.raises(asyncio.CancelledError):
                await module.collect_reference_fx(client, output=tmp_path / "fx")
            assert not client.http.is_closed
    path = next((tmp_path / "fx/runs").iterdir())
    assert json.loads((path / "failure.json").read_bytes())["status"] == "CANCELLED"
    assert not (path / "capture.body").exists() and not (path / "manifest.json").exists()
    assert len(calls) == 2


@pytest.mark.parametrize("change", ["object", "legacy", "foreground", "write_policy", "raw_transport", "account", "params", "redirects"])
async def test_preflight_rejects_nonpaper_or_noncanonical_client_before_any_network(shared, clock, tmp_path, change):
    calls = []
    def handler(request):
        calls.append(request)
        pytest.fail("invalid preflight dispatched HTTP")
    runtime, config = shared
    if change in {"object", "legacy"}:
        client = object() if change == "object" else toss.TossClient(config, transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(module.PaperReferenceFXError):
                await module.collect_reference_fx(client, output=tmp_path / "fx")
        finally:
            if change == "legacy":
                await client.close()
    else:
        async with runtime:
            async with runtime.session(config, priority="foreground" if change == "foreground" else "background",
                    read_only=change != "write_policy", transport=httpx.MockTransport(handler) if change == "raw_transport"
                    else PaperBrokerTransport(httpx.MockTransport(handler))) as client:
                if change == "account":
                    client.http.headers["x-tossinvest-account"] = "private-account"
                elif change == "params":
                    client.http.params = {"dateTime": "2026-01-01"}
                elif change == "redirects":
                    client.http.follow_redirects = True
                with pytest.raises(module.PaperReferenceFXError):
                    await module.collect_reference_fx(client, output=tmp_path / "fx")
    assert not calls and not (tmp_path / "fx").exists()


@pytest.mark.parametrize("name", ["capture.body", "capture.receipt.json", "result.json", "protocol.json", "code/backend/app/paper_reference_fx.py"])
async def test_explicit_loader_rejects_artifact_tampering(shared, clock, tmp_path, name):
    (path, _), _ = await collect(shared, clock, tmp_path / "fx")
    with (path / name).open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(module.PaperReferenceFXError, match="ARTIFACT_CHANGED"):
        module.load_reference_fx(path, as_of=clock[0])


async def test_rehashed_false_derivation_and_code_index_are_rejected(shared, clock, tmp_path):
    (path, _), _ = await collect(shared, clock, tmp_path / "fx")
    original = (path / "manifest.json").read_bytes()
    manifest = json.loads(original)
    result = json.loads((path / "result.json").read_bytes())
    result["reference_fx"] = "1200"
    raw = json.dumps(result).encode()
    (path / "result.json").write_bytes(raw)
    manifest["files"]["result.json"].update(sha256=module.digest(raw), bytes=len(raw))
    (path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(module.PaperReferenceFXError, match="RESULT_CHANGED"):
        module.load_reference_fx(path, as_of=clock[0])
    manifest["code"][module.SOURCES[0]]["sha256"] = "a" * 64
    (path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(module.PaperReferenceFXError, match="CODE_MANIFEST_INVALID"):
        module.load_reference_fx(path, as_of=clock[0])


async def test_symlink_and_public_archive_are_refused(shared, clock, tmp_path):
    (path, _), _ = await collect(shared, clock, tmp_path / "fx")
    linked = tmp_path / "linked"
    linked.symlink_to(path, target_is_directory=True)
    with pytest.raises(module.PaperReferenceFXError):
        module.load_reference_fx(linked, as_of=clock[0])
    target = path / "capture.body"
    raw = target.read_bytes()
    target.unlink()
    outside = tmp_path / "body"
    outside.write_bytes(raw)
    target.symlink_to(outside)
    with pytest.raises(module.PaperReferenceFXError):
        module.load_reference_fx(path, as_of=clock[0])
    target.unlink()
    target.write_bytes(raw)
    os.chmod(target, 0o644)
    with pytest.raises(module.PaperReferenceFXError):
        module.load_reference_fx(path, as_of=clock[0])


async def test_receipt_written_before_parse(shared, clock, tmp_path, monkeypatch):
    original = module._derive
    def checked(raw, receipt, path):
        assert (path / "capture.body").read_bytes() == raw
        assert json.loads((path / "capture.receipt.json").read_bytes()) == receipt
        return original(raw, receipt, path)
    monkeypatch.setattr(module, "_derive", checked)
    await collect(shared, clock, tmp_path / "fx")


@pytest.mark.parametrize("field,value", [("received_at", None), ("received_at", "2026-10-27T01:00:04Z"),
    ("received_at", "2026-10-27T01:00:07Z"), ("actual_request_matches", False), ("redirects", 1)])
async def test_rederived_receipt_rejects_fabricated_receipt_and_clock_bounds(shared, clock, tmp_path, monkeypatch, field, value):
    original = module._receipt
    def altered(*args):
        receipt = original(*args)
        receipt[field] = value
        return receipt
    monkeypatch.setattr(module, "_receipt", altered)
    with pytest.raises(module.PaperReferenceFXError):
        await collect(shared, clock, tmp_path / "fx")
    path = next((tmp_path / "fx/runs").iterdir())
    assert (path / "capture.body").exists() and not (path / "manifest.json").exists()


async def test_private_sink_failure_retains_raw_without_success(shared, clock, tmp_path, monkeypatch):
    original = research_runs.ResearchRun.write_json
    def failed(self, name, value):
        if name == "capture.receipt.json":
            raise OSError("secret-disk-detail")
        return original(self, name, value)
    monkeypatch.setattr(research_runs.ResearchRun, "write_json", failed)
    with pytest.raises(module.PaperReferenceFXError, match="COLLECTION_FAILED"):
        await collect(shared, clock, tmp_path / "fx")
    path = next((tmp_path / "fx/runs").iterdir())
    assert (path / "capture.body").exists() and not (path / "manifest.json").exists()
    assert "secret-disk-detail" not in (path / "failure.json").read_text()


async def test_receipt_at_valid_from_is_inclusive_and_valid_until_is_exclusive(shared, clock, tmp_path):
    value = body()
    value["result"]["validFrom"] = "2026-10-27T01:00:06Z"
    (path, result), _ = await collect(shared, clock, tmp_path / "fx", raw=json.dumps(value).encode())
    assert result["fx_as_of"] == result["valid_from"] and result["reference_is_current"] is True
    at_expiry = module.load_reference_fx(path, as_of=result["valid_until"])
    assert at_expiry["reference_is_current"] is False


async def test_same_borrowed_client_cannot_dispatch_order_or_conversion_write(shared, clock, tmp_path):
    runtime, config = shared
    http, calls = transport(clock)
    async with runtime:
        async with runtime.session(config, priority="background", read_only=True, transport=PaperBrokerTransport(http)) as client:
            await module.collect_reference_fx(client, output=tmp_path / "fx")
            before = list(calls)
            for path in ("/api/v1/orders", "/api/v1/orders/synthetic/cancel", "/api/v1/exchange-rate"):
                with pytest.raises(broker_coordination.CoordinationError, match="PAPER_BROKER_WRITE_BLOCKED"):
                    await client.http.post(path, json={})
            assert calls == before
