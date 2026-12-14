"""Discord task ownership and shutdown ordering; fake callbacks only, no login or messages."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from backend.app import broker_process as process
from scripts import discord_bot as bot
from tests.test_discord_choices import files


@pytest.fixture
def client(tmp_path, monkeypatch):
    config, *_ = files(tmp_path)
    events = []
    async def base_close(self):
        events.append("discord_closed")
    monkeypatch.setattr(discord.Client, "close", base_close)
    value = bot.BriefingClient(config, directory=tmp_path / "discord")
    return value, events


async def test_close_blocks_new_responses_and_drains_existing_before_discord(client, monkeypatch):
    value, events = client
    entered, release = asyncio.Event(), asyncio.Event()
    async def handle(*a, **k):
        events.append("handler_started")
        entered.set()
        try:
            await release.wait()
        finally:
            events.append("handler_cleaned")
    monkeypatch.setattr(value, "_respond", handle)
    handler = asyncio.create_task(value.respond(None, "synthetic"))
    await entered.wait()
    closing = asyncio.create_task(value.close())
    await asyncio.sleep(0)
    assert value._stopping and not closing.done()
    await value.respond(None, "new-work-rejected")
    assert events == ["handler_started"]
    release.set()
    await handler
    await closing
    await value.close()
    assert events == ["handler_started", "handler_cleaned", "discord_closed"]
    assert not value._response_tasks


async def test_reservation_cancellation_cleanup_finishes_before_discord_close(client):
    value, events = client
    running, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def reservation():
        running.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            events.append("reservation_cleaned")
    value.reservation_task = asyncio.create_task(reservation())
    await running.wait()
    closing = asyncio.create_task(value.close())
    await cleaning.wait()
    assert events == [] and not closing.done()
    release.set()
    await closing
    assert events == ["reservation_cleaned", "discord_closed"]
    assert value.reservation_task is None


@pytest.mark.parametrize("nested", [False, True])
async def test_close_from_handler_or_its_manual_child_cannot_wait_for_itself(client, monkeypatch, nested):
    value, events = client
    async def child():
        await value.close()
        events.append("close_returned_to_handler")
    async def handle(*a, **k):
        if nested:
            await asyncio.wait_for(child(), timeout=1)
        else:
            await child()
        events.append("handler_finished")
    monkeypatch.setattr(value, "_respond", handle)
    await asyncio.wait_for(value.respond(None, "synthetic"), timeout=1)
    await asyncio.wait_for(value.close(), timeout=1)
    assert events == ["close_returned_to_handler", "handler_finished", "discord_closed"]


async def test_close_from_reservation_descendant_cannot_deadlock(client, monkeypatch):
    value, events = client
    async def reservation_body():
        async def child():
            await value.close()
            events.append("reservation_requested_close")
        await asyncio.wait_for(child(), timeout=1)
    monkeypatch.setattr(value, "_reservation_loop", reservation_body)
    value.reservation_task = asyncio.create_task(value.reservation_loop())
    await asyncio.gather(value.reservation_task, return_exceptions=True)
    await asyncio.wait_for(value.close(), timeout=1)
    assert "reservation_requested_close" in events
    assert events[-1] == "discord_closed"


async def test_concurrent_repeated_cancelled_close_waiters_do_not_cancel_shared_cleanup(client, monkeypatch):
    value, events = client
    entered, release = asyncio.Event(), asyncio.Event()
    async def handle(*a, **k):
        entered.set()
        await release.wait()
        events.append("handler_finished")
    monkeypatch.setattr(value, "_respond", handle)
    handler = asyncio.create_task(value.respond(None, "synthetic"))
    await entered.wait()
    first, second = asyncio.create_task(value.close()), asyncio.create_task(value.close())
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    assert not first.done() and not second.done() and events == []
    release.set()
    await handler
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert events == ["handler_finished", "discord_closed"]


async def test_handler_repeated_cancellation_cannot_detach_manual_cleanup(client, monkeypatch):
    value, events = client
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def handle(*a, **k):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            events.append("manual_cleaned")
    monkeypatch.setattr(value, "_respond", handle)
    handler = asyncio.create_task(value.respond(None, "synthetic"))
    await entered.wait()
    handler.cancel()
    await cleaning.wait()
    closing = asyncio.create_task(value.close())
    handler.cancel()
    await asyncio.sleep(0)
    assert not handler.done() and not closing.done() and events == []
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await handler
    await closing
    assert events == ["manual_cleaned", "discord_closed"]


async def test_grace_timeout_cancels_once_and_awaits_handler_cleanup(client, monkeypatch):
    value, events = client
    monkeypatch.setattr(bot, "HANDLER_DRAIN_SECONDS", 0)
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def handle(*a, **k):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            events.append("manual_cleaned")
    monkeypatch.setattr(value, "_respond", handle)
    handler = asyncio.create_task(value.respond(None, "synthetic"))
    await entered.wait()
    closing = asyncio.create_task(value.close())
    await cleaning.wait()
    assert events == [] and not closing.done()
    release.set()
    await closing
    with pytest.raises(asyncio.CancelledError):
        await handler
    assert events == ["manual_cleaned", "discord_closed"]


def fake_run(tmp_path, monkeypatch):
    config, *_ = files(tmp_path)
    monkeypatch.setattr(bot, "DIRECTORY", tmp_path / "discord")
    monkeypatch.setattr(bot, "load_connection", lambda *a: config)
    events, received = [], []
    class Client:
        def __init__(self, config, **kwargs):
            self.closed = False
            received.append(kwargs)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            await self.close()
        async def close(self):
            if not self.closed:
                self.closed = True
                events.append("discord_closed")
        def state(self, status):
            events.append(status)
        async def start(self, *a, **k):
            events.append("gateway")
        async def login(self, *a, **k):
            events.append("login")
    monkeypatch.setattr(bot, "BriefingClient", Client)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda *a: None)
    monkeypatch.setattr(loop, "remove_signal_handler", lambda *a: None)
    return events, received


async def test_owned_discord_runtime_outlives_client_shutdown(tmp_path, monkeypatch):
    events, received = fake_run(tmp_path, monkeypatch)
    shared = object()
    @asynccontextmanager
    async def scope(**kwargs):
        assert kwargs == {"runtime": None, "shared_broker_root": tmp_path / "guardian"}
        events.append("runtime_entered")
        try:
            yield shared
        finally:
            events.append("runtime_closed")
    monkeypatch.setattr(process, "broker_process_scope", scope)
    await bot.run(False, shared_broker_root=tmp_path / "guardian")
    assert received == [{"sync_commands": False, "runtime": shared}]
    assert events.index("discord_closed") < events.index("runtime_closed")
    assert events == ["runtime_entered", "STARTING", "gateway", "discord_closed", "STOPPED", "runtime_closed"]


async def test_register_only_ignores_guardian_and_borrowed_runtime_is_never_closed(tmp_path, monkeypatch):
    events, received = fake_run(tmp_path, monkeypatch)
    monkeypatch.setattr(process, "Settings", lambda: pytest.fail("Register-only must not join"))
    await bot.run(True, True, shared_broker_root=tmp_path / "unavailable")
    assert received == [{"sync_commands": True}] and "login" in events and "gateway" not in events
    borrowed = SimpleNamespace(close=AsyncMock())
    await bot.run(False, runtime=borrowed)
    borrowed.close.assert_not_awaited()
    assert received[-1]["runtime"] is borrowed
