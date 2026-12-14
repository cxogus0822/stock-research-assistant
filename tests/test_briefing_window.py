"""Do not revive or notify stale morning reports after their useful window."""

import asyncio
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.app.briefing_window import morning_deadline, us_deadline
from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import KST
from backend.app.us_briefing import session_schedule
from tests.test_us_briefing import config


@pytest.mark.parametrize("stamp", ["2026-11-05T09:30", "2026-11-05T19:40", "2026-11-06T08:30"])
@pytest.mark.parametrize("sent", [False, True])
@pytest.mark.asyncio
async def test_morning_late_delivery_never_contacts_discord(tmp_path, monkeypatch, stamp, sent):
    from backend.app import morning_delivery as delivery

    now = datetime.fromisoformat(stamp).replace(tzinfo=KST)
    day = tmp_path / "2026-11-05"
    day.mkdir()
    # Even a ready update and an existing accepted original cannot reopen the window.
    write_private_json(day / "ready.json", {"status": "READY"})
    receipt = day / "delivery-2026-11-05-0830.json"
    if sent:
        write_private_json(receipt, {"status": "SENT", "started_at": "2026-11-05T08:30:00+09:00"})
    monkeypatch.setattr(delivery, "datetime", SimpleNamespace(now=lambda _: now))
    monkeypatch.setattr(delivery.httpx, "AsyncClient", lambda **kw: pytest.fail("No late HTTP requests"))
    for _ in range(2):
        await delivery.deliver_morning(tmp_path, day)
    assert read_json(day / "automatic-window-closed.json")["status"] == "WINDOW_CLOSED"
    assert not (day / "delivery-2026-11-05-0830-update.json").exists()
    assert not (day / "delivery-2026-11-05-0830-failure.json").exists()
    assert receipt.exists() == sent
    if sent:
        assert read_json(receipt)["status"] == "SENT"


@pytest.mark.parametrize("stamp", ["2026-11-05T09:30", "2026-11-05T19:40", "2026-11-06T04:00"])
@pytest.mark.asyncio
async def test_morning_stale_checkpoint_does_not_start_ai(tmp_path, monkeypatch, stamp):
    from scripts import morning_briefing as scheduler

    now = datetime.fromisoformat(stamp).replace(tzinfo=KST)
    old = tmp_path / "data/briefings/morning/2026-11-05"
    work = old / "081000"
    write_private_json(work / "prepare-checkpoint.json", {"stage": "SELECTED"})
    write_private_json(old / "preparation-pending.json", {"date": old.name})
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "now_kst", lambda: now)
    monkeypatch.setattr(scheduler, "load_connection", lambda _: {"schedule_enabled": True})
    monkeypatch.setattr(scheduler, "resumable_run", lambda day, **kw: work if day == old else None)
    prepare = AsyncMock()
    monkeypatch.setattr(scheduler, "timed_prepare", prepare)
    await scheduler.run("prepare")
    prepare.assert_not_awaited()
    assert (work / "prepare-checkpoint.json").exists()
    assert (old / "preparation-pending.json").exists()


@pytest.mark.asyncio
async def test_morning_inflight_work_is_cancelled_at_deadline(tmp_path, monkeypatch):
    from scripts import morning_briefing as scheduler

    deadline = morning_deadline("2026-11-05")
    began = time.monotonic()
    monkeypatch.setattr(scheduler, "now_kst", lambda: deadline - timedelta(seconds=.1)
                        + timedelta(seconds=time.monotonic() - began))
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "load_connection", lambda _: {"schedule_enabled": True})
    day = tmp_path / "data/briefings/morning/2026-11-05"
    work = day / "081000"
    work.mkdir(parents=True)
    monkeypatch.setattr(scheduler, "resumable_run", lambda *a, **kw: work)
    stopped = []

    async def prepare(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(True)

    monkeypatch.setattr(scheduler, "timed_prepare", prepare)
    await scheduler.run("prepare")
    assert stopped == [True]
    assert read_json(work / "state.json")["status"] == "WINDOW_CLOSED"
    assert not (day / "ready.json").exists()
    assert not (day / "retry-state.json").exists()


@pytest.mark.asyncio
async def test_morning_pages_stop_when_clock_crosses_deadline(tmp_path, monkeypatch):
    from backend.app import morning_delivery as delivery

    deadline = morning_deadline("2026-11-05")
    current = [deadline - timedelta(seconds=1)]
    monkeypatch.setattr(delivery, "datetime", SimpleNamespace(now=lambda _: current[0]))
    posted = []

    def handle(request):
        posted.append(request)
        current[0] = deadline
        return httpx.Response(200, json={"id": "1", "channel_id": config()["channel_id"]})

    async with httpx.AsyncClient(base_url="https://discord.com", transport=httpx.MockTransport(handle)) as http:
        status = await delivery.post_pages(http, config(), ["first", "second"], tmp_path / "delivery.json",
                                           key="morning", deadline=deadline)
    assert status == "WINDOW_CLOSED" and len(posted) == 1
    assert read_json(tmp_path / "delivery.json")["pages"][0]["status"] == "ACCEPTED"


@pytest.mark.parametrize("day,expected", [("2026-10-30", "2026-10-30T23:00:00+09:00"),
                                         ("2026-11-05", "2026-11-06T00:00:00+09:00")])
def test_us_recovery_boundary_tracks_dst_and_korean_midnight(tmp_path, day, expected):
    from scripts import us_briefing as scheduler

    schedule = session_schedule(datetime.fromisoformat(day + "T20:00:00+09:00"))
    deadline = us_deadline(schedule)
    assert deadline.astimezone(KST).isoformat() == expected
    assert scheduler.needs_recovery(tmp_path, deadline - timedelta(seconds=1), schedule)
    assert not scheduler.needs_recovery(tmp_path, deadline, schedule)
    assert not scheduler.needs_recovery(tmp_path, deadline + timedelta(days=1), schedule)


@pytest.mark.parametrize("catchup", [False, True])
@pytest.mark.parametrize("days_late", [0, 1])
@pytest.mark.asyncio
async def test_us_expired_recovery_cannot_post_even_frozen_receipts(tmp_path, catchup, days_late):
    from backend.app.us_delivery import deliver_us

    schedule = session_schedule(datetime(2026, 11, 5, 20, tzinfo=KST))
    suffix = "catchup" if catchup else "recovery"
    receipt = tmp_path / f"delivery-us-{schedule['date']}-{suffix}.json"
    write_private_json(receipt, {"version": 2, "status": "REJECTED", "pages": ["stale"]})
    handle = AsyncMock()
    async with httpx.AsyncClient(base_url="https://discord.com", transport=httpx.MockTransport(handle)) as http:
        result = await deliver_us(config(), tmp_path, us_deadline(schedule) + timedelta(days=days_late),
                                  schedule, recovery=True, catchup=catchup, http=http)
    assert result == "WINDOW_CLOSED"
    handle.assert_not_awaited()
    assert read_json(receipt)["status"] == "REJECTED"


@pytest.mark.parametrize("action", ["tick", "recover"])
@pytest.mark.asyncio
async def test_us_scheduler_closes_at_deadline_without_ai_or_send(tmp_path, monkeypatch, action):
    from scripts import us_briefing as scheduler

    now = datetime(2026, 11, 6, 0, tzinfo=KST)  # November 5's session, exactly open + 30m.
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "datetime", SimpleNamespace(now=lambda _: now))
    monkeypatch.setattr(scheduler, "load_connection", lambda _: config())
    prepare, send = AsyncMock(), AsyncMock()
    monkeypatch.setattr(scheduler, "prepare_us", prepare)
    monkeypatch.setattr(scheduler, "deliver_us", send)
    await scheduler.run(action)
    prepare.assert_not_awaited()
    send.assert_not_awaited()
    day = tmp_path / "data/briefings/us/2026-11-05"
    assert read_json(day / "automatic-window-closed.json")["status"] == "WINDOW_CLOSED"


@pytest.mark.asyncio
async def test_us_running_recovery_uses_remaining_window_not_full_attempt(tmp_path, monkeypatch):
    from scripts import us_briefing as scheduler

    deadline = datetime(2026, 11, 6, 0, tzinfo=KST)
    current = [deadline - timedelta(seconds=15)]
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "datetime", SimpleNamespace(now=lambda _: current[0]))
    monkeypatch.setattr(scheduler, "load_connection", lambda _: config())
    monkeypatch.setattr(scheduler, "prepare_us", AsyncMock())
    budgets = []

    async def expire(operation, timeout):
        budgets.append(timeout)
        operation.close()
        current[0] = deadline
        raise TimeoutError

    monkeypatch.setattr(scheduler.asyncio, "wait_for", expire)
    send = AsyncMock()
    monkeypatch.setattr(scheduler, "deliver_us", send)
    await scheduler.run("recover")
    assert budgets == [15]
    send.assert_not_awaited()
    day = tmp_path / "data/briefings/us/2026-11-05"
    assert read_json(day / "automatic-window-closed.json")["status"] == "WINDOW_CLOSED"
    assert not (day / "retry-state.json").exists()


@pytest.mark.asyncio
async def test_us_recovery_page_deadline_is_capped_at_session_cutoff(tmp_path, monkeypatch):
    from backend.app import us_delivery as delivery
    from tests.test_us_briefing import artifact

    schedule = session_schedule(datetime(2026, 11, 5, 23, tzinfo=KST))
    deadline = us_deadline(schedule)
    now = deadline - timedelta(seconds=10)
    value = artifact(now)
    value["report"]["recovery"] = True
    write_private_json(tmp_path / "recovery-ready.json", value)
    post = AsyncMock(return_value="SENT")
    monkeypatch.setattr(delivery, "post_us_pages", post)
    async with httpx.AsyncClient(base_url="https://discord.com", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"guild_id": config()["guild_id"], "type": 0})
    )) as http:
        await delivery.deliver_us(config(), tmp_path, now, schedule, recovery=True, http=http)
    assert post.await_args.kwargs["deadline"] == deadline
