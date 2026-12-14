"""Opt-in process ownership and scheduler branch isolation; no broker or messaging I/O."""
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app import broker_process as process
from backend.app.korean_research import KST
from scripts import discord_bot, morning_briefing, us_briefing

NOW = datetime(2026, 10, 27, 6, 0, tzinfo=KST)


class ReachedPreparation(Exception):
    pass


def owner_fixture(monkeypatch):
    events, owners = [], []
    config = SimpleNamespace(dry_run=True, data_source="toss")
    monkeypatch.setattr(process, "Settings", lambda: config)
    class Owner:
        def __init__(self, root, settings, *, guardian):
            assert settings is config and guardian is True
            self.root = root
            owners.append(self)
            events.append("constructed")
        async def __aenter__(self):
            events.append("entered")
            return self
        async def close(self):
            events.append("closed")
    monkeypatch.setattr(process, "BrokerRuntime", Owner)
    return events, owners


async def test_default_and_borrowed_scope_do_not_read_settings_or_own_runtime(monkeypatch):
    monkeypatch.setattr(process, "Settings", lambda: pytest.fail("No ambient credentials expected"))
    borrowed = SimpleNamespace(close=AsyncMock())
    async with process.broker_process_scope() as current:
        assert current is None
    async with process.broker_process_scope(runtime=borrowed) as current:
        assert current is borrowed
    borrowed.close.assert_not_awaited()


@pytest.mark.parametrize("root", ["relative", "", Path("../root")])
async def test_shared_scope_requires_explicit_absolute_root_without_constructing_owner(monkeypatch, root):
    monkeypatch.setattr(process, "Settings", lambda: pytest.fail("Validation must come first"))
    with pytest.raises(ValueError, match="SHARED_BROKER_ROOT_ABSOLUTE_REQUIRED"):
        async with process.broker_process_scope(shared_broker_root=root):
            pytest.fail("Scope unexpectedly entered")


async def test_owned_scope_joins_guardian_and_closes_once_after_body_failure(monkeypatch, tmp_path):
    events, owners = owner_fixture(monkeypatch)
    with pytest.raises(ReachedPreparation):
        async with process.broker_process_scope(shared_broker_root=tmp_path) as owner:
            assert owner is owners[0]
            events.append("body")
            raise ReachedPreparation
    assert events == ["constructed", "entered", "body", "closed"]


async def test_guardian_join_failure_never_yields_legacy_fallback(monkeypatch, tmp_path):
    events, _ = owner_fixture(monkeypatch)
    async def fail(self):
        events.append("join_failed")
        raise ValueError("GUARDIAN_NOT_AVAILABLE")
    monkeypatch.setattr(process.BrokerRuntime, "__aenter__", fail)
    with pytest.raises(ValueError, match="GUARDIAN_NOT_AVAILABLE"):
        async with process.broker_process_scope(shared_broker_root=tmp_path):
            pytest.fail("Must not fall back")
    assert events == ["constructed", "join_failed", "closed"]


async def test_repeated_owner_cancellation_waits_for_owned_close(monkeypatch, tmp_path):
    events, _ = owner_fixture(monkeypatch)
    entered, closing, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def close(self):
        closing.set()
        await finish.wait()
        events.append("closed")
    monkeypatch.setattr(process.BrokerRuntime, "close", close)
    async def body():
        async with process.broker_process_scope(shared_broker_root=tmp_path):
            entered.set()
            await asyncio.Event().wait()
    task = asyncio.create_task(body())
    await entered.wait()
    task.cancel()
    await closing.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and "closed" not in events
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events.count("closed") == 1


def scheduler_setup(tmp_path, monkeypatch, module, *, stage="PREPARE", now=NOW):
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "load_connection", lambda *a: {"schedule_enabled": True, "us_schedule_enabled": True})
    if module is morning_briefing:
        monkeypatch.setattr(module, "now_kst", lambda: now)
        monkeypatch.setattr(module, "resumable_run", lambda *a, **k: None)
    else:
        monkeypatch.setattr(module, "datetime", SimpleNamespace(now=lambda tz: now))
        schedule = dict(is_session=True, date="2026-10-26", send_at=(now + timedelta(hours=2)).isoformat())
        monkeypatch.setattr(module, "session_schedule", lambda *a: schedule)
        monkeypatch.setattr(module, "phase", lambda *a: stage)
        monkeypatch.setattr(module, "needs_recovery", lambda *a: False)
        monkeypatch.setattr(module, "preparation_complete", lambda *a: False)
    monkeypatch.setattr(process, "Settings", lambda: pytest.fail("This branch must not join guardian"))


@pytest.mark.parametrize("action,stage", [("send", "SEND"), ("tick", "SEND"), ("tick", "IDLE"), ("collect", "IDLE")])
async def test_us_nonbroker_branches_do_not_depend_on_guardian(tmp_path, monkeypatch, action, stage):
    scheduler_setup(tmp_path, monkeypatch, us_briefing, stage=stage)
    deliver = AsyncMock(return_value="OK")
    monkeypatch.setattr(us_briefing, "deliver_us", deliver)
    monkeypatch.setattr(us_briefing, "collect_macro_sources", AsyncMock(return_value={"original_count": 0, "summary_count": 0}))
    monkeypatch.setattr(us_briefing, "collect_us_news", AsyncMock(return_value={"original_count": 0, "failures": []}))
    await us_briefing.run(action, shared_broker_root=tmp_path / "unavailable-guardian")
    assert deliver.await_count == (1 if stage == "SEND" else 0)


@pytest.mark.parametrize("action", ["send", "prepare"])
async def test_kr_send_and_no_pending_prepare_do_not_join_guardian(tmp_path, monkeypatch, action):
    scheduler_setup(tmp_path, monkeypatch, morning_briefing, now=NOW.replace(hour=12))
    from backend.app import morning_delivery
    delivery = AsyncMock()
    monkeypatch.setattr(morning_delivery, "deliver_morning", delivery)
    await morning_briefing.run(action, shared_broker_root=tmp_path / "unavailable-guardian")
    assert delivery.await_count == (1 if action == "send" else 0)


@pytest.mark.parametrize("module,action", [(morning_briefing, "prepare"), (us_briefing, "prepare"), (us_briefing, "recover")])
async def test_actual_preparation_borrows_the_owned_guardian_runtime_and_drains_on_failure(tmp_path, monkeypatch, module, action):
    scheduler_setup(tmp_path, monkeypatch, module)
    events, owners = owner_fixture(monkeypatch)
    async def prepare(*a, **kwargs):
        assert kwargs["runtime"] is owners[0]
        events.append("prepare")
        raise ReachedPreparation
    monkeypatch.setattr(module, "timed_prepare" if module is morning_briefing else "prepare_us", prepare)
    with pytest.raises(ReachedPreparation):
        await module.run(action, shared_broker_root=tmp_path / "guardian")
    assert events == ["constructed", "entered", "prepare", "closed"]


async def test_us_already_ready_recovery_delivers_without_joining_guardian(tmp_path, monkeypatch):
    scheduler_setup(tmp_path, monkeypatch, us_briefing)
    directory = tmp_path / "data/briefings/us/2026-10-26"
    directory.mkdir(parents=True)
    us_briefing.write_private_json(directory / "recovery-ready.json", {"report": {"followup": True}})
    monkeypatch.setattr(us_briefing, "validate_us_artifact", lambda *a, **k: None)
    delivery = AsyncMock(return_value="OK")
    monkeypatch.setattr(us_briefing, "deliver_us", delivery)
    await us_briefing.run("recover", shared_broker_root=tmp_path / "guardian")
    delivery.assert_awaited_once()


@pytest.mark.parametrize("module,arguments", [(morning_briefing, ("send",)), (us_briefing, ("collect",)), (discord_bot, (False, True))])
async def test_conflicting_borrowed_and_owned_options_refuse_before_configuration_reads(monkeypatch, module, arguments):
    monkeypatch.setattr(module, "load_connection", lambda *a: pytest.fail("No config read before option validation"))
    with pytest.raises(ValueError, match="BROKER_PROCESS_OPTIONS_CONFLICT"):
        await module.run(*arguments, runtime=object(), shared_broker_root=Path("/explicit/guardian"))


@pytest.mark.parametrize("module,args", [(morning_briefing, ["send"]), (us_briefing, ["send"]), (discord_bot, ["--register-only"])])
@pytest.mark.parametrize("explicit", [False, True])
def test_cli_only_forwards_root_when_explicitly_supplied(monkeypatch, module, args, explicit):
    calls = []
    async def run(*a, **k):
        calls.append((a, k))
    monkeypatch.setattr(module, "run", run)
    argv = ["entrypoint", *args, *(["--shared-broker-root", "/explicit/guardian"] if explicit else [])]
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr(module.logging, "disable", lambda *a: None)
    assert module.main() == 0
    kwargs = calls[0][1]
    assert kwargs.get("shared_broker_root") == (Path("/explicit/guardian") if explicit else None)
    assert ("shared_broker_root" in kwargs) is explicit
