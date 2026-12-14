"""Temporary roots and synthetic captures only; never network or broker calls."""
import asyncio
import hashlib
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.app import noise_runtime_observations as observations
from backend.app.market import calendar
from backend.app.paper_profile import create_noise_boot_audit, create_noise_profile
from tests.test_paper_profile import settings

NOW = datetime(2026, 10, 26, 14, tzinfo=timezone.utc)


def observation_case(tmp_path, monkeypatch, *, limits=None):
    """Reusable real profile/boot owner with one synthetic, preserved code file."""
    now = NOW
    monkeypatch.setattr(observations, "utcnow", lambda: now)
    source = tmp_path / "strategy.py"
    source.write_text("STRATEGY_VERSION = 1\n")
    paths = {"strategy.py": source}
    base = tmp_path / "profiles"
    profile = create_noise_profile(base, "noise-observation-test", reference_fx="1352.95",
        fx_as_of=now.isoformat(), fx_source="Synthetic reference assumption",
        settings=settings(), source_paths=paths)
    binding = dict(inputs_archive_id="1" * 64, context_sha256="2" * 64, day="2026-10-26")
    boot = create_noise_boot_audit(base, profile,
        noise_binding={**binding, "action_checkpoint": dict(context_sha256="2" * 64,
                                                            head="3" * 64, count=1)},
        source_paths=paths)
    closing = calendar().session_close(binding["day"]).to_pydatetime()
    root = tmp_path / "rest"
    owner = observations.RuntimeObservations(root, profile=profile, boot_directory=boot,
        binding=binding, closing=closing, limits=limits)
    return SimpleNamespace(owner=owner, profile=profile, boot_directory=boot, binding=binding,
                           closing=closing, now=now, root=root, paths=paths)


def candle(raw=b'{"result":{"candles":[]}}'):
    return dict(schema_version=1, request=dict(method="GET", origin="https://openapi.tossinvest.com",
        path="/api/v1/candles", query=dict(symbol="SOXL", interval="1m", count="200",
                                          adjusted="false", before=NOW.isoformat())),
        response=dict(status=200, received_at=NOW.isoformat(), payload_sha256=hashlib.sha256(raw).hexdigest(),
                      body_size=len(raw)), raw=raw)


def action(raw=b'{"count":0,"next":null,"previous":null,"results":[]}'):
    url = "https://www.nyse.com/api/market-status/corporate-actions?test=synthetic"
    return dict(source="nyse", page=1, raw=raw,
        receipt=dict(request_url=url, response_url=url, request_sha256=hashlib.sha256(url.encode()).hexdigest(),
                     status=200, received_at=NOW.isoformat(), raw_sha256=hashlib.sha256(raw).hexdigest(),
                     body_size=len(raw), content_type="application/json", date=None, age=None))


async def begin(case, kind="prefix"):
    window = (dict(symbol="SOXL", interval="1m", start="2026-10-26T13:31:00+00:00",
                   before=case.now.isoformat(), max_pages=3) if kind == "prefix"
              else dict(symbol="SOXL", day=case.binding["day"]))
    return await case.owner.begin(kind, requested_at=case.now, window=window, attempt_number=1)


def archived(key="a"):
    return SimpleNamespace(archive_id=key * 64, report=lambda: {"complete": True, "as_of": NOW.isoformat()})


def attempt_path(case, attempt):
    return case.root / case.owner.summary()["path"].split("/")[-1] / "attempts" / attempt.attempt_id


def test_real_boot_fixture_is_private_and_source_not_copied_per_attempt(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    assert case.owner.available
    assert (case.boot_directory.stat().st_mode & 0o777) == 0o700
    assert case.owner.identity["boot_sha256"] == hashlib.sha256((case.boot_directory / "boot.json").read_bytes()).hexdigest()
    asyncio.run(case.owner.close())
    assert not list(case.root.rglob("strategy.py"))


@pytest.mark.asyncio
async def test_capture_ack_then_publication_and_seal_are_verified(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    value = candle()
    await attempt.candle(value)
    path = attempt_path(case, attempt)
    assert (path / "captures/000001.body").read_bytes() == value["raw"]
    assert json.loads((path / "captures/000001.receipt.json").read_bytes()) == {k: v for k, v in value.items() if k != "raw"}
    result = await attempt.publish(archived)
    assert result.archive_id == "a" * 64
    terminal = json.loads((path / "result.json").read_bytes())
    assert terminal["status"] == "ARCHIVED" and terminal["consumer_used"] is None and terminal["consumer_use_verified"] is False
    summary = await case.owner.close()
    assert summary["artifact_verified"] is True and summary["evidence_incomplete"] is None
    assert summary["captures"] == 1 and summary["archives"][0]["archive_id"] == "a" * 64
    assert summary["market_feed_complete"] is False and summary["execution_verified"] is False
    assert summary["preparse_failure_bodies_preserved"] is False
    assert summary["budget_scope"] == "runtime_partial_raw_journal"
    assert summary == await case.owner.close()
    assert not case.owner.available


@pytest.mark.asyncio
async def test_semantically_invalid_body_is_preserved_before_publisher_failure(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    raw = b'{"result":{"candles":[{"invalid":true}]}}'
    await attempt.candle(candle(raw))
    await attempt.fail(stage="VALIDATE", code="VALIDATE_FAILED")
    summary = await case.owner.close()
    assert (attempt_path(case, attempt) / "captures/000001.body").read_bytes() == raw
    assert summary["artifact_verified"] and summary["evidence_incomplete"]
    assert summary["failed_attempts"] == [attempt.attempt_id]


@pytest.mark.asyncio
async def test_actions_capture_is_original_and_mutable_metadata_cannot_change_it(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case, "actions")
    value = action()
    original = value["receipt"].copy()
    await attempt.action(value)
    value["receipt"]["received_at"] = "2030-01-01T00:00:00+00:00"
    case.owner.binding["day"] = "2099-01-01"
    case.owner.identity["boot_id"] = "0" * 32
    await attempt.publish(archived)
    assert json.loads((attempt_path(case, attempt) / "captures/000001.receipt.json").read_bytes()) == original
    summary = await case.owner.close()
    assert summary["artifact_verified"]
    summary["binding"]["day"] = "2099-01-01"
    assert case.owner.summary()["binding"] == case.binding


@pytest.mark.asyncio
async def test_preparse_failure_is_explicit_capture_zero(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    await attempt.fail(stage="COLLECT", code="COLLECT_FAILED")
    result = await case.owner.close()
    assert result["captures"] == 0 and result["evidence_incomplete"] is True
    assert result["artifact_verified"] is True
    assert result["returned_capture_only"] and not result["preparse_failure_bodies_preserved"]


@pytest.mark.asyncio
async def test_abandoned_begin_is_cancelled_on_close(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    result = await case.owner.close()
    terminal = json.loads((attempt_path(case, attempt) / "result.json").read_bytes())
    assert terminal["status"] == "CANCELLED" and terminal["stage"] == "SHUTDOWN"
    assert result["cancelled_attempts"] == [attempt.attempt_id]
    assert result["artifact_verified"] and result["evidence_incomplete"]


@pytest.mark.asyncio
async def test_capacity_reserved_before_get_and_latched_without_file_spam(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch, limits={"raw_bytes": 60 * 1024 * 1024})
    first = await begin(case)
    with pytest.raises(observations.NoiseObservationError, match="CAPACITY_LIMIT"):
        await begin(case, "actions")
    assert not case.owner.available
    for _ in range(3):
        with pytest.raises(observations.NoiseObservationError, match="UNAVAILABLE"):
            await begin(case)
    await first.fail(stage="COLLECT", code="COLLECT_FAILED")
    result = await case.owner.close()
    assert result["status"] == "LIMITED" and result["attempts"] == 1
    assert result["artifact_verified"]


@pytest.mark.asyncio
async def test_unused_reservation_released_but_captured_bytes_remain_charged(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch, limits={"raw_bytes": 60 * 1024 * 1024 + 1024})
    for _ in range(3):
        attempt = await begin(case)
        await attempt.candle(candle())
        await attempt.publish(archived)
    result = await case.owner.close()
    assert result["captures"] == 3 and result["raw_bytes"] == 3 * len(candle()["raw"])


@pytest.mark.parametrize("suffix", [".receipt.json", ".record.json"])
@pytest.mark.asyncio
async def test_partial_write_preserves_orphan_and_never_acknowledges(tmp_path, monkeypatch, suffix):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    original = observations.fs._write
    def broken(fd, name, raw):
        if name.endswith(suffix):
            raise OSError("SENSITIVE_SOURCE_EXCEPTION")
        return original(fd, name, raw)
    monkeypatch.setattr(observations.fs, "_write", broken)
    with pytest.raises(observations.NoiseObservationError, match="STORAGE_FAILED") as error:
        await attempt.candle(candle())
    assert "SENSITIVE" not in str(error.value)
    assert (attempt_path(case, attempt) / "captures/000001.body").exists()
    pending = case.owner.summary()
    assert pending["captures"] == 0 and not case.owner.available
    assert pending["raw_bytes"] == len(candle()["raw"])
    assert pending["acknowledged_raw_bytes"] == 0 and pending["acknowledged_capture_count"] == 0
    monkeypatch.setattr(observations.fs, "_write", original)
    await attempt.fail(stage="SAVE_CAPTURE", code="SAVE_CAPTURE_FAILED")
    result = await case.owner.close()
    assert not result["artifact_verified"] and result["evidence_incomplete"]
    assert result["orphan_count"] == (1 if suffix == ".receipt.json" else 2)


@pytest.mark.parametrize("target", ["body", "receipt", "ack", "request", "result", "boot", "source"])
@pytest.mark.asyncio
async def test_final_verify_rejects_tampering(tmp_path, monkeypatch, target):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    await attempt.candle(candle())
    await attempt.publish(archived)
    path = attempt_path(case, attempt)
    targets = {"body": path / "captures/000001.body", "receipt": path / "captures/000001.receipt.json",
               "ack": path / "captures/000001.record.json", "request": path / "request.json",
               "result": path / "result.json", "boot": case.boot_directory / "boot.json",
               "source": case.boot_directory / "code/strategy.py"}
    with targets[target].open("ab") as output:
        output.write(b" ")
    result = await case.owner.close()
    assert not result["artifact_verified"] and result["status"] == "FAILED"


@pytest.mark.asyncio
async def test_cancel_while_waiting_writer_still_stores_raw_and_drain_is_bounded(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    first, second = await begin(case), await begin(case, "actions")
    original, entered, release = observations.fs._write, threading.Event(), threading.Event()
    def blocked(fd, name, raw):
        if name == "000001.body" and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(fd, name, raw)
    monkeypatch.setattr(observations.fs, "_write", blocked)
    a = asyncio.create_task(first.candle(candle()))
    assert await asyncio.to_thread(entered.wait, 5)
    b = asyncio.create_task(second.action(action()))
    await asyncio.sleep(0)
    b.cancel()
    await asyncio.sleep(0)
    b.cancel()
    assert not b.done()
    release.set()
    await a
    with pytest.raises(asyncio.CancelledError):
        await b
    assert (attempt_path(case, second) / "captures/000001.record.json").exists()
    await first.publish(archived)
    await second.fail(status="CANCELLED", stage="COLLECT", code="CANCELLED")
    result = await case.owner.close()
    assert result["captures"] == 2 and result["artifact_verified"]
    assert not case.owner._tasks


@pytest.mark.asyncio
async def test_publish_cancel_keeps_successful_archive_id_and_terminal(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    await attempt.candle(candle())
    entered, release = threading.Event(), threading.Event()
    def publisher():
        entered.set()
        assert release.wait(5)
        return archived("b")
    task = asyncio.create_task(attempt.publish(publisher))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await attempt.fail(status="CANCELLED", stage="PUBLISH", code="CANCELLED")
    terminal = json.loads((attempt_path(case, attempt) / "result.json").read_bytes())
    assert terminal["status"] == "ARCHIVED" and terminal["archive_id"] == "b" * 64
    assert (await case.owner.close())["archives"][0]["archive_id"] == "b" * 64


@pytest.mark.asyncio
async def test_terminal_failure_takes_precedence_over_cancellation(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    await attempt.candle(candle())
    original, entered, release = observations.fs._write, threading.Event(), threading.Event()
    def broken(fd, name, raw):
        if name == "result.json":
            entered.set()
            assert release.wait(5)
            raise OSError("PRIVATE")
        return original(fd, name, raw)
    monkeypatch.setattr(observations.fs, "_write", broken)
    task = asyncio.create_task(attempt.publish(archived))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    release.set()
    with pytest.raises(observations.NoiseObservationError, match="STORAGE_FAILED"):
        await task
    result = await case.owner.close()
    assert not result["artifact_verified"] and result["archives"][0]["archive_id"] == "a" * 64
    assert result["unsealed_attempts"] == [attempt.attempt_id]


@pytest.mark.asyncio
async def test_repeated_close_cancellation_waits_for_owned_write_and_releases_fds(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    original, entered, release = observations.fs._write, threading.Event(), threading.Event()
    def blocked(fd, name, raw):
        if name == "000001.body":
            entered.set()
            assert release.wait(5)
        return original(fd, name, raw)
    monkeypatch.setattr(observations.fs, "_write", blocked)
    sink = asyncio.create_task(attempt.candle(candle()))
    assert await asyncio.to_thread(entered.wait, 5)
    closer = asyncio.create_task(case.owner.close())
    await asyncio.sleep(0)
    closer.cancel()
    await asyncio.sleep(0)
    closer.cancel()
    assert not closer.done() and not case.owner.available
    release.set()
    await sink
    with pytest.raises(asyncio.CancelledError):
        await closer
    result = await case.owner.close()
    assert result["artifact_verified"] and result["cancelled_attempts"] == [attempt.attempt_id]
    with pytest.raises(OSError):
        os.fstat(case.owner._directory)


@pytest.mark.asyncio
async def test_deadline_refuses_new_attempt_but_existing_raw_drains(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    monkeypatch.setattr(observations, "utcnow", lambda: case.closing + timedelta(seconds=1))
    assert not case.owner.available
    await attempt.candle(candle())
    await attempt.publish(archived)
    with pytest.raises(observations.NoiseObservationError, match="UNAVAILABLE"):
        await begin(case)
    result = await case.owner.close()
    assert result["artifact_verified"] and result["status"] == "LIMITED"


@pytest.mark.asyncio
async def test_failed_seal_returns_fixed_failure_summary(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    original = observations.fs._write
    def broken(fd, name, raw):
        if name == "seal.json":
            raise OSError("SECRET")
        return original(fd, name, raw)
    monkeypatch.setattr(observations.fs, "_write", broken)
    result = await case.owner.close()
    assert result["status"] == "FAILED" and not result["artifact_verified"]
    assert "SECRET" not in json.dumps(result)


@pytest.mark.parametrize("mutation", ["binding", "profile", "boot", "source", "symlink", "permission"])
def test_setup_checks_source_and_identity_before_journal_publication(tmp_path, monkeypatch, mutation):
    case = observation_case(tmp_path, monkeypatch)
    asyncio.run(case.owner.close())
    if mutation == "binding":
        case.binding["context_sha256"] = "f" * 64
    elif mutation == "profile":
        case.profile["sha256"] = "f" * 64
    elif mutation == "boot":
        data = json.loads((case.boot_directory / "boot.json").read_bytes())
        data["profile_sha256"] = "f" * 64
        (case.boot_directory / "boot.json").write_text(json.dumps(data))
    elif mutation == "source":
        (case.boot_directory / "code/strategy.py").write_text("CHANGED")
    elif mutation == "symlink":
        (case.boot_directory / "code/strategy.py").unlink()
        (case.boot_directory / "code/strategy.py").symlink_to(case.paths["strategy.py"])
    else:
        case.boot_directory.chmod(0o755)
    before = set(case.root.iterdir())
    with pytest.raises(observations.NoiseObservationError):
        observations.RuntimeObservations(case.root, profile=case.profile, boot_directory=case.boot_directory,
            binding=case.binding, closing=case.closing)
    assert set(case.root.iterdir()) == before


@pytest.mark.asyncio
async def test_limited_admission_does_not_drop_already_reserved_response_or_publication(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch, limits={"raw_bytes": 60 * 1024 * 1024})
    admitted = await begin(case)
    with pytest.raises(observations.NoiseObservationError, match="CAPACITY_LIMIT"):
        await begin(case, "actions")
    assert not case.owner.available
    await admitted.candle(candle())
    await admitted.publish(archived)
    result = await case.owner.close()
    assert result["status"] == "LIMITED" and result["artifact_verified"]
    assert result["acknowledged_raw_bytes"] == len(candle()["raw"])
    assert result["acknowledged_capture_count"] == 1 and result["orphan_count"] == 0
    assert result["archives"][0]["archive_id"] == "a" * 64


@pytest.mark.asyncio
async def test_other_attempt_io_failure_does_not_drop_already_reserved_response(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    first, second = await begin(case), await begin(case, "actions")
    original = observations.fs._write
    def broken(fd, name, raw):
        if name == "000001.receipt.json":
            raise OSError("PRIVATE_IO")
        return original(fd, name, raw)
    monkeypatch.setattr(observations.fs, "_write", broken)
    with pytest.raises(observations.NoiseObservationError, match="STORAGE_FAILED"):
        await first.candle(candle())
    monkeypatch.setattr(observations.fs, "_write", original)
    assert not case.owner.available
    await second.action(action())
    await second.publish(archived)
    await first.fail(stage="SAVE_CAPTURE", code="SAVE_CAPTURE_FAILED")
    result = await case.owner.close()
    assert result["captures"] == 1 and result["orphan_count"] == 1
    assert result["status"] == "FAILED" and not result["artifact_verified"]


@pytest.mark.asyncio
async def test_publisher_semantic_failure_does_not_latch_journal_storage_failure(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    await attempt.candle(candle())
    def reject():
        raise ValueError("SENSITIVE_INVALID_PAGE_DETAIL")
    with pytest.raises(observations.NoiseObservationError, match="PUBLISH_FAILED") as error:
        await attempt.publish(reject)
    assert "SENSITIVE" not in str(error.value)
    assert case.owner.available
    await attempt.fail(stage="PUBLISH", code="PUBLISH_FAILED")
    assert (await case.owner.close())["artifact_verified"]


@pytest.mark.parametrize("flag", ["complete", "usable_for_paper_context"])
@pytest.mark.asyncio
async def test_archived_incomplete_report_remains_visible(tmp_path, monkeypatch, flag):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    await attempt.candle(candle())
    await attempt.publish(lambda: SimpleNamespace(archive_id="a" * 64, report=lambda: {flag: False}))
    terminal = json.loads((attempt_path(case, attempt) / "result.json").read_bytes())
    assert terminal["status"] == "ARCHIVED" and terminal["archive_report_flags"] == {flag: False}
    result = await case.owner.close()
    assert result["artifact_verified"] and result["evidence_incomplete"]


@pytest.mark.parametrize("limits", [{"attempts": 1}, {"captures": 3}, {"metadata_bytes": 2 * 1024 * 1024}])
@pytest.mark.asyncio
async def test_each_capacity_class_rejects_before_new_attempt_files(tmp_path, monkeypatch, limits):
    case = observation_case(tmp_path, monkeypatch, limits=limits)
    first = await begin(case)
    await first.candle(candle())
    await first.publish(archived)
    kind = "actions" if "metadata_bytes" in limits else "prefix"
    with pytest.raises(observations.NoiseObservationError, match="CAPACITY_LIMIT"):
        await begin(case, kind)
    result = await case.owner.close()
    assert result["attempts"] == 1 and result["artifact_verified"]


@pytest.mark.asyncio
async def test_actual_ack_file_order_and_private_permissions(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    original, written = observations.fs._write, []
    def traced(fd, name, raw):
        result = original(fd, name, raw)
        written.append(name)
        return result
    monkeypatch.setattr(observations.fs, "_write", traced)
    await attempt.candle(candle())
    assert written == ["000001.body", "000001.receipt.json", "000001.record.json"]
    for child in (attempt_path(case, attempt) / "captures").iterdir():
        assert child.stat().st_mode & 0o777 == 0o600
    await attempt.publish(archived)
    assert (await case.owner.close())["artifact_verified"]


@pytest.mark.asyncio
async def test_replaced_attempt_directory_cannot_redirect_ack(tmp_path, monkeypatch):
    case = observation_case(tmp_path, monkeypatch)
    attempt = await begin(case)
    path = attempt_path(case, attempt)
    path.rename(path.with_name("detached"))
    path.mkdir(mode=0o700)
    (path / "captures").mkdir(mode=0o700)
    with pytest.raises(observations.NoiseObservationError, match="DIRECTORY_CHANGED"):
        await attempt.candle(candle())
    assert not list((path / "captures").iterdir())
    assert not case.owner.available
    assert not (await case.owner.close())["artifact_verified"]
