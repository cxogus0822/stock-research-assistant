"""Regression coverage for the 2026-09-30 cached filing incident."""
import json
from datetime import datetime, timedelta

import httpx
import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import KST, source_available
from backend.app.morning_briefing import ready_artifact
from backend.app.morning_sources import enrich_originals

NOW = datetime(2026, 9, 30, 8, 30, tzinfo=KST)


def cached_source():
    return {"url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260929000001",
            "published_at": "2026-09-29T23:59:59.999999+09:00",
            "captured_at": "2026-09-29T13:01:23+09:00",
            "timestamp_precision": "DATE_ONLY_UPPER_BOUND"}


def test_previous_day_cache_preserves_both_original_timestamps():
    source = cached_source()
    before = dict(source)
    assert source_available(source, NOW)
    assert source == before
    # Even with a cached original we retain the conservative publication cutoff.
    assert not source_available(source, NOW - timedelta(days=1))
    for change in ({"timestamp_precision": "EXACT"}, {"timestamp_precision": None},
                   {"captured_at": "2026-09-28T13:01:23+09:00"},
                   {"captured_at": "2026-09-30T08:31:00+09:00"},
                   {"published_at": "2026-09-29T15:00:00+09:00"}):
        assert not source_available({**source, **change}, NOW)
    assert source_available({**source, "captured_at": "2026-09-30T08:00:00+09:00"}, NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_count", [1, 9])
async def test_enrichment_reuses_same_day_cached_original_on_next_morning(tmp_path, monkeypatch, selected_count):
    class Clock:
        @staticmethod
        def now(tz):
            return NOW

    class Dart:
        def __init__(self, key):
            pass

        async def document(self, receipt):
            raise AssertionError("Cached original should be reused")

        async def financial_statements(self, *args, **kwargs):
            return {"accounts": []}

        async def close(self):
            pass

    monkeypatch.setattr("backend.app.morning_sources.DartClient", Dart)
    monkeypatch.setattr("backend.app.morning_sources.datetime", Clock)
    write_private_json(tmp_path / "data/opendart/credentials.json", {"api_key": "test"})
    receipt = "20260929000001"
    cache = tmp_path / f"data/briefings/research/disclosure-originals/{receipt}.json"
    write_private_json(cache, {"rcept_no": receipt, "captured_at": cached_source()["captured_at"],
                              "archive_sha256": "test", "documents": [{"text": "계약 공시 원문"}]})
    before = cache.read_bytes()
    row = {**cached_source(), "code": "123456", "corp_code": "test", "rcept_no": receipt,
           "catalyst_review": True, "risk_review": False}
    rows = []
    for i in range(selected_count):
        receipt_i = str(int(receipt) + i)
        copy = {**read_json(cache), "rcept_no": receipt_i}
        write_private_json(cache.with_name(receipt_i + '.json'), copy)
        rows.append({**row, "rcept_no": receipt_i})
    packets = await enrich_originals(tmp_path, {"all_filings": rows,
        "screening_receipts": [r['rcept_no'] for r in rows]}, ["123456"], NOW, tmp_path)
    assert len(packets[0]['originals']) == selected_count
    assert packets[0]['omitted_originals'] == 0
    assert not packets[0]["failures"]
    evidence = packets[0]["originals"][0]
    assert evidence["timestamp_precision"] == "DATE_ONLY_UPPER_BOUND"
    assert evidence["captured_at"] == row["captured_at"]
    assert source_available(evidence, NOW)
    assert cache.read_bytes() == before


@pytest.mark.asyncio
async def test_failure_notice_does_not_block_recovered_report_and_retries_deduplicate(tmp_path, monkeypatch):
    import backend.app.morning_delivery as delivery

    class Clock:
        @staticmethod
        def now(tz):
            return NOW

    config = {"send_enabled": True, "schedule_enabled": True, "live_trading_enabled": False,
              "channel_id": "123", "guild_id": "456", "bot_token": "test"}
    monkeypatch.setattr(delivery, "datetime", Clock)
    monkeypatch.setattr(delivery, "load_connection", lambda path: config)
    monkeypatch.setattr("backend.app.morning_briefing.now_kst", lambda: NOW)
    calls = []

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"guild_id": "456", "type": 0})
        calls.append(request)
        return httpx.Response(200, json={"id": str(len(calls)), "channel_id": "123"})

    client = httpx.AsyncClient
    monkeypatch.setattr(delivery.httpx, "AsyncClient", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handle)))
    await delivery.deliver_morning(tmp_path, tmp_path)
    await delivery.deliver_morning(tmp_path, tmp_path)
    failure = read_json(tmp_path / "delivery-2026-09-30-0830-failure.json")
    assert failure["kind"] == "FAILURE_NOTICE" and failure["status"] == "SENT"
    assert len(calls) == 1
    write_private_json(tmp_path / "ready.json", ready_artifact(
        "2026-09-30", "2026-09-30T08:10:00+09:00", "검증된 당일 보고서",
        report={"large_audit_fixture": "x" * 2_100_000}))
    await delivery.deliver_morning(tmp_path, tmp_path)
    await delivery.deliver_morning(tmp_path, tmp_path)
    receipt = read_json(tmp_path / "delivery-2026-09-30-0830.json")
    assert receipt["kind"] == "BRIEFING" and receipt["status"] == "SENT"
    assert len(calls) == 2
    (tmp_path / "ready.json").unlink()
    await delivery.deliver_morning(tmp_path, tmp_path)
    assert len(calls) == 2  # Do not replace an accepted report with an error notice.


@pytest.mark.asyncio
async def test_preparation_continues_past_delivery_time_in_bounded_attempts(tmp_path, monkeypatch):
    import backend.app.morning_briefing as morning

    monkeypatch.setattr(morning, "now_kst", lambda: NOW - timedelta(minutes=11))
    async def prepare(*args, **kwargs):
        return {"status": "READY"}

    seen = []
    async def wait(coroutine, *, timeout):
        seen.append(timeout)
        return await coroutine

    monkeypatch.setattr(morning, "prepare_morning", prepare)
    monkeypatch.setattr(morning.asyncio, "wait_for", wait)
    assert (await morning.timed_prepare(tmp_path, tmp_path))["status"] == "READY"
    assert seen == [1700]
    monkeypatch.setattr(morning, "now_kst", lambda: NOW)
    assert (await morning.timed_prepare(tmp_path, tmp_path))["status"] == "READY"
    assert seen == [1700, 1700]


@pytest.mark.asyncio
@pytest.mark.parametrize("later", [NOW + timedelta(minutes=35), NOW + timedelta(minutes=59)])
async def test_late_report_sends_once_with_original_date_and_cutoff(tmp_path, monkeypatch, later):
    import backend.app.morning_delivery as delivery

    day = tmp_path / "2026-09-30"
    day.mkdir()
    config = {"send_enabled": True, "schedule_enabled": True, "live_trading_enabled": False,
              "channel_id": "123", "guild_id": "456", "bot_token": "test"}

    class Clock:
        @staticmethod
        def now(tz):
            return later

    monkeypatch.setattr(delivery, "datetime", Clock)
    monkeypatch.setattr(delivery, "load_connection", lambda path: config)
    monkeypatch.setattr("backend.app.morning_briefing.now_kst", lambda: later)
    value = ready_artifact("2026-09-30", "2026-09-30T08:10:00+09:00", "## 검증된 브리핑")
    write_private_json(day / "ready.json", value)
    contents = []

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"guild_id": "456", "type": 0})
        contents.append(request.content.decode())
        return httpx.Response(200, json={"id": str(len(contents)), "channel_id": "123"})

    client = httpx.AsyncClient
    monkeypatch.setattr(delivery.httpx, "AsyncClient", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handle)))
    await delivery.deliver_morning(tmp_path, day)
    await delivery.deliver_morning(tmp_path, day)
    assert len(contents) == 1
    assert "2026-09-30 브리핑" in contents[0]
    assert "정보 기준 09/30 08:10 KST" in contents[0]
    assert "매수 전 현재가 확인" in contents[0]
    assert read_json(day / "delivery-2026-09-30-0830.json")["status"] == "SENT"


@pytest.mark.asyncio
async def test_finished_refresh_after_early_report_sends_one_dated_update(tmp_path, monkeypatch):
    import backend.app.morning_delivery as delivery

    day = tmp_path / "2026-09-30"
    day.mkdir()
    current = [NOW]

    class Clock:
        @staticmethod
        def now(tz):
            return current[0]

    config = {"send_enabled": True, "schedule_enabled": True, "live_trading_enabled": False,
              "channel_id": "123", "guild_id": "456", "bot_token": "test"}
    monkeypatch.setattr(delivery, "datetime", Clock)
    monkeypatch.setattr(delivery, "load_connection", lambda path: config)
    monkeypatch.setattr("backend.app.morning_briefing.now_kst", lambda: NOW - timedelta(minutes=1))
    write_private_json(day / "ready.json", ready_artifact(day.name,
                       "2026-09-30T07:40:00+09:00", "## 이른 보고서"))
    messages = []

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"guild_id": "456", "type": 0})
        messages.append(json.loads(request.content)["content"])
        return httpx.Response(200, json={"id": str(len(messages)), "channel_id": "123"})

    client = httpx.AsyncClient
    monkeypatch.setattr(delivery.httpx, "AsyncClient", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handle)))
    await delivery.deliver_morning(tmp_path, day)
    current[0] = NOW + timedelta(minutes=35)
    monkeypatch.setattr("backend.app.morning_briefing.now_kst", lambda: current[0])
    write_private_json(day / "ready.json", ready_artifact(day.name,
                       "2026-09-30T08:10:00+09:00", "## 완료된 갱신"))
    await delivery.deliver_morning(tmp_path, day)
    await delivery.deliver_morning(tmp_path, day)
    assert len(messages) == 2 and "추가 분석 완료" in messages[1]
    assert "정보 기준 09/30 08:10 KST" in messages[1]
    assert read_json(day / "delivery-2026-09-30-0830-update.json")["status"] == "SENT"


@pytest.mark.asyncio
@pytest.mark.parametrize("later", [NOW + timedelta(minutes=35), NOW + timedelta(minutes=59)])
async def test_scheduler_resumes_unfinished_work_after_send_time(tmp_path, monkeypatch, later):
    from scripts import morning_briefing as scheduler

    base = tmp_path / "data/briefings/morning"
    day = base / "2026-09-30"
    work = day / "074000-testless"
    work.mkdir(parents=True)
    write_private_json(day / "preparation-pending.json", {"date": day.name})
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "now_kst", lambda: later)
    monkeypatch.setattr(scheduler, "load_connection", lambda path: {"schedule_enabled": True})
    monkeypatch.setattr(scheduler, "resumable_run", lambda path, **kwargs: work if path == day and not (work / "ready.json").exists() else None)
    resumed = []

    async def prepare(root, directory, **kwargs):
        resumed.append(directory)
        return ready_artifact(day.name, "2026-09-30T08:10:00+09:00", "준비 완료")

    monkeypatch.setattr(scheduler, "timed_prepare", prepare)
    monkeypatch.setattr("backend.app.morning_briefing.now_kst", lambda: later)
    await scheduler.run("prepare")
    assert resumed == [work]
    assert read_json(day / "ready.json")["date"] == day.name
    if later.date().isoformat() != day.name:
        assert not (base / later.date().isoformat() / "ready.json").exists()


@pytest.mark.asyncio
async def test_source_collection_retry_after_midnight_keeps_original_cutoff(tmp_path, monkeypatch):
    import backend.app.morning_briefing as morning

    day = tmp_path / "data/briefings/morning/2026-09-30"
    work = day / "retry"
    work.mkdir(parents=True)
    cutoff = "2026-09-30T06:30:00+09:00"
    write_private_json(day / "preparation-pending.json", {"date": day.name, "information_cutoff": cutoff})
    later = NOW + timedelta(days=1, hours=1)
    monkeypatch.setattr(morning, "now_kst", lambda: later)
    requested = []

    async def calendar(date):
        requested.append(date)
        return {"today": {"integrated": {"regularMarket": True}}}

    monkeypatch.setattr(morning, "market_calendar", calendar)

    async def universe():
        return {"stocks": []}

    async def discovery(*args, **kwargs):
        return {"all_filings": []}

    async def news(*args, **kwargs):
        return {"articles": []}

    monkeypatch.setattr(morning, "collect_universe", universe)
    monkeypatch.setattr(morning, "collect_discovery", discovery)
    monkeypatch.setattr(morning, "collect_news", news)
    monkeypatch.setattr(morning, "analysis_window", lambda calendar, at: {"start_date": "2026-09-29"})
    monkeypatch.setattr(morning, "filings_in_window", lambda scan, window: [])
    result = await morning.prepare_morning(tmp_path, work)
    assert str(requested[0]) == day.name
    assert result["date"] == day.name and result["information_cutoff"] == cutoff
