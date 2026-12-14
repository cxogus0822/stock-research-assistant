"""Explicit runtime propagation; temporary data, no HTTP, Discord login or orders."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app import morning_briefing as morning
from backend.app import us_briefing as overseas
from backend.app.korean_research import KST
from scripts import discord_bot
from scripts import morning_briefing as morning_cli
from scripts import us_briefing as us_cli
from tests.test_discord_choices import files

NOW = datetime(2026, 10, 27, 6, 0, tzinfo=KST)


class ReachedBroker(Exception):
    pass


async def test_morning_timed_owner_borrows_runtime_without_closing_it(tmp_path, monkeypatch):
    runtime = SimpleNamespace(close=AsyncMock())
    prepare = AsyncMock(return_value={"status": "READY"})
    monkeypatch.setattr(morning, "prepare_morning", prepare)
    assert await morning.timed_prepare(tmp_path, tmp_path, testing=True, runtime=runtime) == {"status": "READY"}
    prepare.assert_awaited_once_with(tmp_path, tmp_path, testing=True, runtime=runtime)
    runtime.close.assert_not_awaited()


async def test_morning_all_broker_stages_receive_same_borrowed_runtime(tmp_path, monkeypatch):
    runtime = object()
    monkeypatch.setattr(morning, "now_kst", lambda: NOW)
    monkeypatch.setattr(morning, "load_checkpoint", lambda *args: None)
    monkeypatch.setattr(morning, "save_checkpoint", lambda *args: None)
    calendar = AsyncMock(return_value={"today": {"integrated": {"regularMarket": True}}})
    universe = AsyncMock(return_value={"stocks": []})
    prices = AsyncMock(side_effect=ReachedBroker)
    monkeypatch.setattr(morning, "market_calendar", calendar)
    monkeypatch.setattr(morning, "collect_universe", universe)
    monkeypatch.setattr(morning, "analysis_window", lambda *args: {"start_date": "2026-10-26"})
    monkeypatch.setattr(morning, "collect_discovery", AsyncMock(return_value={}))
    monkeypatch.setattr(morning, "collect_news", AsyncMock(return_value={"articles": []}))
    monkeypatch.setattr(morning, "filings_in_window", lambda *args: [{}])
    monkeypatch.setattr(morning, "screen_all", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(morning, "select_audited", AsyncMock(return_value={"codes": ["005930"], "filing_receipts": []}))
    monkeypatch.setattr(morning, "enrich_originals", AsyncMock(return_value=[]))
    monkeypatch.setattr(morning, "collect_candidate_prices", prices)
    with pytest.raises(ReachedBroker):
        await morning.prepare_morning(tmp_path, tmp_path / "work", runtime=runtime)
    calendar.assert_awaited_once_with(NOW.date(), runtime=runtime)
    universe.assert_awaited_once_with(runtime=runtime)
    prices.assert_awaited_once_with(["005930"], {"stocks": []}, runtime=runtime)


async def test_candidate_price_batches_keep_runtime_and_all_candidates(monkeypatch):
    runtime = object()
    seen = []

    async def prepare(evidence, universe, **kwargs):
        assert kwargs == {"runtime": runtime}
        codes = [row["code"] for row in evidence["stocks"]]
        seen.extend(codes)
        return {"all_rows": codes, "research_input": {"stocks": codes}}

    monkeypatch.setattr(morning, "prepare", prepare)
    codes = [str(index).zfill(6) for index in range(101)]
    result = await morning.collect_candidate_prices(codes, {"stocks": codes}, runtime=runtime)
    assert seen == codes == result["all_rows"] == result["research_input"]["stocks"]


async def test_us_preparation_passes_runtime_before_analysis(tmp_path, monkeypatch):
    runtime = object()
    market = AsyncMock(side_effect=ReachedBroker)
    monkeypatch.setattr(overseas, "collect_market", market)
    schedule = {"is_session": True, "date": "2026-10-26", "send_at": NOW.isoformat()}
    with pytest.raises(ReachedBroker):
        await overseas.prepare_us(tmp_path, tmp_path / "work", now=NOW, recovery=True,
                                  schedule_override=schedule, runtime=runtime)
    market.assert_awaited_once_with(schedule, runtime=runtime)


async def test_morning_scheduler_passes_runtime_only_to_preparation(tmp_path, monkeypatch):
    runtime = object()
    monkeypatch.setattr(morning_cli, "ROOT", tmp_path)
    monkeypatch.setattr(morning_cli, "now_kst", lambda: NOW)
    monkeypatch.setattr(morning_cli, "load_connection", lambda *args: {"schedule_enabled": True})
    monkeypatch.setattr(morning_cli, "resumable_run", lambda *args, **kwargs: None)
    prepare = AsyncMock(side_effect=ReachedBroker)
    monkeypatch.setattr(morning_cli, "timed_prepare", prepare)
    with pytest.raises(ReachedBroker):
        await morning_cli.run("prepare", runtime=runtime)
    assert prepare.await_count == 1
    assert prepare.await_args.kwargs == {"testing": False, "runtime": runtime}


async def test_us_scheduler_passes_runtime_to_recovery_without_broker_fallback(tmp_path, monkeypatch):
    runtime = object()
    now = datetime(2026, 10, 26, 22, 45, tzinfo=KST)
    monkeypatch.setattr(us_cli, "ROOT", tmp_path)
    monkeypatch.setattr(us_cli, "datetime", SimpleNamespace(now=lambda tz: now))
    monkeypatch.setattr(us_cli, "load_connection", lambda *args: {"us_schedule_enabled": True})
    schedule = overseas.session_schedule(now)
    monkeypatch.setattr(us_cli, "session_schedule", lambda *args: schedule)
    monkeypatch.setattr(us_cli, "phase", lambda *args: "PREPARE")
    prepare = AsyncMock(side_effect=ReachedBroker)
    monkeypatch.setattr(us_cli, "prepare_us", prepare)
    with pytest.raises(ReachedBroker):
        await us_cli.run("recover", runtime=runtime)
    assert prepare.await_count == 1
    assert prepare.await_args.kwargs == {"recovery": True, "runtime": runtime}


async def test_discord_factories_receive_runtime_without_connecting_or_closing_owner(tmp_path, monkeypatch):
    config, _, _, _, _ = files(tmp_path)
    runtime = SimpleNamespace(close=AsyncMock())
    seen = []

    def broker(controls, **kwargs):
        seen.append((controls, kwargs))
        return object()

    monkeypatch.setattr(discord_bot, "ManualBroker", broker)
    monkeypatch.setattr(discord_bot, "USManualBroker", broker)
    async with discord_bot.BriefingClient(config, directory=tmp_path / "discord", runtime=runtime) as client:
        client.manual_orders.factory({"market": "KR"})
        client.us_manual_orders.factory({"market": "US"})
    assert seen == [({"market": "KR"}, {"runtime": runtime}), ({"market": "US"}, {"runtime": runtime})]
    runtime.close.assert_not_awaited()
