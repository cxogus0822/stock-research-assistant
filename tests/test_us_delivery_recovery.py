import copy
import fcntl
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import KST
from backend.app.us_briefing import artifact_for, session_schedule
from backend.app.us_delivery import deliver_us, validate_us_artifact
from backend.app.us_discord_delivery import post_us_pages
from scripts import us_briefing as scheduler
from tests.test_us_briefing import artifact, config

NOW = datetime(2026, 9, 30, 22, tzinfo=KST)


def success():
    return httpx.Response(200, json={"id": "987", "channel_id": config()["us_channel_id"]})


async def send(http, path, pages, clock, sleep=AsyncMock()):
    return await post_us_pages(
        http,
        config(),
        pages,
        path,
        key="day",
        kind="BRIEFING",
        clock=lambda: clock[0],
        deadline=NOW + timedelta(minutes=20),
        sleep=sleep,
    )


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413])
async def test_rejected_middle_page_resumes_after_restart_without_repeating_accepted(tmp_path, status):
    path = tmp_path / "delivery.json"
    posted = []

    def handler(request):
        posted.append(json.loads(request.content)["content"])
        if len(posted) == 2:
            return httpx.Response(status)
        return success()

    async with httpx.AsyncClient(
        base_url="https://discord.com", transport=httpx.MockTransport(handler)
    ) as http:
        assert await send(http, path, ["first", "second", "third"], [NOW]) == "REJECTED"
        assert await send(http, path, ["changed report"], [NOW]) == "SENT"
        assert await send(http, path, [], [NOW]) == "SENT"
    assert [s.split("\n")[0] for s in posted] == ["first", "second", "second", "third"]
    assert all(p["status"] == "ACCEPTED" for p in read_json(path)["progress"])


async def test_429_honors_retry_after_and_persists_long_wait(tmp_path):
    path = tmp_path / "delivery.json"
    calls = []
    clock = [NOW]

    async def sleep(delay):
        calls.append(("sleep", delay))
        clock[0] += timedelta(seconds=delay)

    responses = iter(
        [
            httpx.Response(429, json={"retry_after": 2.5}),
            httpx.Response(429, headers={"Retry-After": "65"}),
            success(),
        ]
    )

    def handler(request):
        calls.append(("post", clock[0]))
        return next(responses)

    async with httpx.AsyncClient(
        base_url="https://discord.com", transport=httpx.MockTransport(handler)
    ) as http:
        assert await send(http, path, ["page"], clock, sleep) == "RETRY_WAIT"
        assert calls[1] == ("sleep", 2.5)
        assert await send(http, path, [], clock, sleep) == "RETRY_WAIT"
        assert len(calls) == 3
        clock[0] += timedelta(seconds=65)
        assert await send(http, path, [], clock, sleep) == "SENT"


@pytest.mark.parametrize("mode", ["match", "absent", "wrong_author", "wrong_content", "wrong_nonce"])
async def test_unknown_response_reconciles_own_exact_message_before_continuing(tmp_path, mode):
    path = tmp_path / "delivery.json"
    posted = []

    def handler(request):
        if request.method == "GET":
            message = {
                **posted[0],
                "id": "111",
                "channel_id": config()["us_channel_id"],
                "author": {"id": config()["application_id"]},
            }
            if mode == "absent":
                return httpx.Response(200, json=[])
            if mode == "wrong_author":
                message["author"]["id"] = "other"
            if mode == "wrong_content":
                message["content"] = "different"
            if mode == "wrong_nonce":
                message["nonce"] = "different"
            return httpx.Response(200, json=[message])
        posted.append(json.loads(request.content))
        if len(posted) == 1:
            raise httpx.ReadTimeout("unknown")
        return success()

    async with httpx.AsyncClient(
        base_url="https://discord.com", transport=httpx.MockTransport(handler)
    ) as http:
        assert await send(http, path, ["first", "second"], [NOW]) == "UNCERTAIN"
        assert await send(http, path, [], [NOW]) == ("SENT" if mode == "match" else "UNCERTAIN")
    assert len(posted) == (2 if mode == "match" else 1)


@pytest.mark.parametrize("fault", ["crash", "connect", "server"])
async def test_crash_connection_failure_and_server_ambiguity(tmp_path, fault):
    path = tmp_path / "delivery.json"
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=[])
        if len(calls) == 1:
            if fault == "crash":
                raise KeyboardInterrupt()
            if fault == "connect":
                raise httpx.ConnectTimeout("test")
            return httpx.Response(503)
        return success()

    async with httpx.AsyncClient(
        base_url="https://discord.com", transport=httpx.MockTransport(handler)
    ) as http:
        if fault == "crash":
            with pytest.raises(KeyboardInterrupt):
                await send(http, path, ["page"], [NOW])
        else:
            assert await send(http, path, ["page"], [NOW]) == (
                "REJECTED" if fault == "connect" else "UNCERTAIN"
            )
        assert await send(http, path, [], [NOW]) == ("SENT" if fault == "connect" else "UNCERTAIN")
    assert calls.count("POST") == (2 if fault == "connect" else 1)


async def test_send_window_expires_without_late_posts(tmp_path):
    handler = AsyncMock(return_value=success())
    async with httpx.AsyncClient(
        base_url="https://discord.com", transport=httpx.MockTransport(handler)
    ) as http:
        assert (
            await send(http, tmp_path / "receipt.json", ["page"], [NOW + timedelta(minutes=20)])
            == "WINDOW_EXPIRED"
        )
    handler.assert_not_awaited()


async def test_failure_notice_does_not_consume_real_briefing_and_real_resume_survives_missing_artifact(
    tmp_path,
):
    posted = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"guild_id": config()["guild_id"], "type": 0})
        posted.append(json.loads(request.content)["content"])
        return success()

    async with httpx.AsyncClient(
        base_url="https://discord.com", transport=httpx.MockTransport(handler)
    ) as http:
        schedule = session_schedule(NOW)
        assert await deliver_us(config(), tmp_path, NOW, schedule, http=http) == "SENT"
        assert read_json(tmp_path / "delivery-state.json")["kind"] == "FAILURE_NOTICE"
        write_private_json(tmp_path / "ready.json", artifact(NOW))
        assert await deliver_us(config(), tmp_path, NOW, schedule, http=http) == "SENT"
        assert read_json(tmp_path / "delivery-state.json")["kind"] == "BRIEFING"
        (tmp_path / "ready.json").unlink()
        assert await deliver_us(config(), tmp_path, NOW, schedule, http=http) == "SENT"
    assert len(posted) == 2 and "분석을 완료하지" in posted[0] and posted[1] == "미국 브리핑"


async def test_delivery_lock_and_wrong_channel_do_not_post(tmp_path):
    handler = AsyncMock(return_value=httpx.Response(200, json={"guild_id": "wrong", "type": 0}))
    async with httpx.AsyncClient(
        base_url="https://discord.com", transport=httpx.MockTransport(handler)
    ) as http:
        with (tmp_path / "delivery.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert (
                await deliver_us(config(), tmp_path, NOW, session_schedule(NOW), http=http)
                == "ALREADY_RUNNING"
            )
            handler.assert_not_awaited()
        with pytest.raises(ValueError, match="CHANNEL_MISMATCH"):
            await deliver_us(config(), tmp_path, NOW, session_schedule(NOW), http=http)
    assert all(c.args[0].method == "GET" for c in handler.call_args_list)
    assert read_json(tmp_path / "delivery-state.json")["status"] == "FAILED"


def test_markers_do_not_hide_missing_invalid_or_changed_schedule(tmp_path):
    marker = tmp_path / "prepare-completed.json"
    schedule = session_schedule(NOW)
    write_private_json(marker, {"schedule": schedule})
    assert not scheduler.preparation_complete(tmp_path, marker, NOW, schedule)
    write_private_json(tmp_path / "ready.json", artifact(NOW))
    assert scheduler.preparation_complete(tmp_path, marker, NOW, schedule)
    changed = {**schedule, "send_at": (NOW + timedelta(minutes=30)).isoformat()}
    assert not scheduler.preparation_complete(tmp_path, marker, NOW, changed)
    (tmp_path / "ready.json").write_text("{broken")
    assert not scheduler.preparation_complete(tmp_path, marker, NOW, schedule)


@pytest.mark.parametrize("held_lock", ["news.lock", "job.lock"])
async def test_background_work_cannot_suppress_send(tmp_path, monkeypatch, held_lock):
    base = tmp_path / "data/briefings/us"
    base.mkdir(parents=True)
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "datetime", SimpleNamespace(now=lambda _: NOW))
    monkeypatch.setattr(scheduler, "load_connection", lambda _: config())
    delivery = AsyncMock(return_value="SENT")
    monkeypatch.setattr(scheduler, "deliver_us", delivery)
    with (base / held_lock).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        await scheduler.run("tick")
    delivery.assert_awaited_once()


def test_test_artifact_cannot_be_sent_as_regular_and_secrets_not_logged():
    a = artifact(NOW)
    a["report"]["testing"] = True
    with pytest.raises(ValueError):
        validate_us_artifact(a, NOW, session_schedule(NOW))
    assert scheduler.safe_reason(ValueError("https://token-private.example")) == "ValueError"
    assert scheduler.safe_reason(ValueError("US_TOO_MANY_PAGES")) == "US_TOO_MANY_PAGES"


@pytest.mark.parametrize("char", ["가", "😀"])
def test_ten_full_length_stock_analyses_fit_without_discarding_last_stock(char, monkeypatch):
    monkeypatch.setattr("backend.app.us_briefing.datetime", SimpleNamespace(now=lambda _: NOW))
    row = {
        "symbol": "ABC",
        "name": char * 50,
        "action": "관망",
        "grade": {"stars": 3, "score": 60},
        "plan": {"reason": char * 180},
        "facts": [char * 350] * 4,
        **{
            k: char * 350
            for k in (
                "conclusion",
                "impact",
                "financial_read",
                "priced_in",
                "risk",
                "invalidation",
                "next_check",
            )
        },
    }
    report = {
        "report_type": "US_RESEARCH_V1",
        "date": NOW.date().isoformat(),
        "information_cutoff": NOW.isoformat(),
        "generated_at": NOW.isoformat(),
        "market_summary": char * 350,
        "stocks": [{**copy.deepcopy(row), "symbol": f"ABC{i}"} for i in range(10)],
        "coverage": {
            "universe_count": 5000,
            "original_count": 200,
            "candidate_count": 100,
            "reviewed_count": 20,
            "start_date": "2026-09-29",
        },
    }
    a = artifact_for(report)
    assert "ABC9" in "\n".join(a["pages"])
    assert all(len(p.encode("utf-16-le")) // 2 <= 1900 for p in a["pages"])


async def test_damaged_archive_and_slow_news_do_not_discard_usable_analysis(tmp_path, monkeypatch):
    import backend.app.us_briefing as briefing
    from backend.app.us_sources import archived_articles

    class Clock(datetime):
        @staticmethod
        def now(tz):
            return NOW - timedelta(minutes=30)

    monkeypatch.setattr(briefing, "datetime", Clock)

    archive = tmp_path / "data/briefings/us/news/2026-09-30"
    archive.mkdir(parents=True)
    (archive / "broken.json").write_text("{broken")
    failures = []
    assert archived_articles(tmp_path, NOW - timedelta(days=1), NOW, failures=failures) == []
    assert failures == [{"stage": "archive", "id": "broken"}]
    monkeypatch.setattr(briefing, "collect_market", AsyncMock(return_value={}))
    monkeypatch.setattr(briefing, "collect_us_news", AsyncMock(side_effect=TimeoutError))
    monkeypatch.setattr(briefing, "collect_macro_sources", AsyncMock(return_value={"sources": {}}))
    monkeypatch.setattr(briefing, "collect_sec", AsyncMock(return_value=([], {}, {})))
    monkeypatch.setattr(briefing, "collect_financials", AsyncMock(return_value={}))
    work = tmp_path / "work"
    work.mkdir()
    result = await briefing.prepare_us(tmp_path, work)
    assert result["report"]["coverage"]["collection"]["incomplete"] is True
    assert "일부 뉴스 수집" in "\n".join(result["pages"])


async def test_failed_refresh_keeps_previous_valid_report(tmp_path, monkeypatch):
    base = tmp_path / "data/briefings/us"
    directory = base / "2026-09-30"
    write_private_json(directory / "ready.json", artifact(NOW))
    saved = (directory / "ready.json").read_bytes()
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "datetime", SimpleNamespace(now=lambda _: NOW - timedelta(minutes=25)))
    monkeypatch.setattr(scheduler, "load_connection", lambda _: config())
    monkeypatch.setattr(
        scheduler, "prepare_us", AsyncMock(side_effect=ValueError("AI_AUTH_LIMIT_OR_RESPONSE_FAILED"))
    )
    with pytest.raises(ValueError, match="AI_AUTH"):
        await scheduler.run("tick")
    assert (directory / "ready.json").read_bytes() == saved
    assert not (directory / "refresh-completed.json").exists()
    assert read_json(base / "latest-state.json")["reason"] == "AI_AUTH_LIMIT_OR_RESPONSE_FAILED"


async def test_resume_uses_frozen_pages_when_artifact_disappears(tmp_path):
    data = artifact(NOW)
    data["pages"] = ["first", "second"]
    from backend.app.us_discord_delivery import digest

    data["content_sha256"] = digest(data["pages"])
    write_private_json(tmp_path / "ready.json", data)
    posted = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"guild_id": config()["guild_id"], "type": 0})
        posted.append(json.loads(request.content)["content"])
        return httpx.Response(403) if len(posted) == 2 else success()

    async with httpx.AsyncClient(
        base_url="https://discord.com", transport=httpx.MockTransport(handler)
    ) as http:
        assert await deliver_us(config(), tmp_path, NOW, session_schedule(NOW), http=http) == "REJECTED"
        (tmp_path / "ready.json").unlink()
        assert (
            await deliver_us(config(), tmp_path, NOW + timedelta(minutes=5), session_schedule(NOW), http=http)
            == "SENT"
        )
    assert [p.split("\n")[0] for p in posted] == ["first", "second", "second"]


def test_delivery_status_distinguishes_notice_from_report_and_expired_retry(tmp_path):
    from backend.app.discord_commands import CommandService

    c = config()
    ctx = dict(
        application_id=c["application_id"],
        user_id=c["owner_user_id"],
        guild_id=c["guild_id"],
        channel_id=c["us_channel_id"],
        interaction_id="55555555555555555",
    )
    service = CommandService(c, tmp_path / "discord")
    state = tmp_path / "briefings/us/2026-09-30/delivery-state.json"
    write_private_json(state, {"status": "SENT", "kind": "FAILURE_NOTICE"})
    assert "분석 실패 안내: 발송 완료" in service.handle("상태", ctx, now=NOW)["content"]
    write_private_json(state, {"status": "RETRY_WAIT", "kind": "BRIEFING"})
    assert "발송 기한 종료" in service.handle("상태", ctx, now=NOW + timedelta(minutes=21))["content"]


def test_unfinished_empty_report_is_not_a_valid_briefing():
    value = artifact(NOW)
    value['report']['coverage'] = {'reviewed_count': 0, 'pending_candidates': 754}
    value['report']['stocks'] = []
    with pytest.raises(ValueError, match='US_ANALYSIS_EMPTY_WITH_PENDING_WORK'):
        validate_us_artifact(value, NOW, session_schedule(NOW))
    value['report']['coverage'] = {'reviewed_count': 0, 'pending_candidates': 0}
    assert validate_us_artifact(value, NOW, session_schedule(NOW))


def test_incomplete_data_without_stocks_is_not_a_valid_no_opportunity_result():
    value = artifact(NOW)
    value['report'].update(stocks=[], coverage={'source_incomplete': True})
    with pytest.raises(ValueError, match='US_ANALYSIS_EMPTY_WITH_PENDING_WORK'):
        validate_us_artifact(value, NOW, session_schedule(NOW))


def test_auto_recovery_checks_content_not_only_sent_receipt(tmp_path):
    late = NOW + timedelta(minutes=45)
    schedule = session_schedule(late)
    assert scheduler.needs_recovery(tmp_path, late, schedule)
    assert not scheduler.needs_recovery(tmp_path, NOW, schedule)
    assert not scheduler.needs_recovery(tmp_path, NOW+timedelta(hours=3), schedule)
    assert not scheduler.needs_recovery(tmp_path, NOW+timedelta(hours=12), schedule)
    write_private_json(tmp_path/'delivery-us-2026-09-30-preopen.json', {'status': 'SENT'})
    empty = artifact(NOW)
    empty['report'].update(stocks=[], coverage={'pending_candidates': 20})
    write_private_json(tmp_path/'ready.json', empty)
    assert scheduler.needs_recovery(tmp_path, late, schedule)
    empty['report']['stocks'] = [{'symbol': 'TEST'}]
    write_private_json(tmp_path/'ready.json', empty)
    assert scheduler.needs_recovery(tmp_path, late, schedule)  # Sent partial results need finishing.
    write_private_json(tmp_path/'ready.json', artifact(NOW))
    assert scheduler.needs_recovery(tmp_path, late, schedule)  # Initial report alone cannot hide a failed refresh.
    write_private_json(tmp_path/'refresh-completed.json', {'schedule': schedule, 'status': 'READY'})
    assert not scheduler.needs_recovery(tmp_path, late, schedule)
    (tmp_path/'ready.json').unlink()
    write_private_json(tmp_path/'delivery-us-2026-09-30-recovery.json', {'status': 'SENT'})
    assert scheduler.needs_recovery(tmp_path, late, schedule)
    recovered = artifact(NOW)
    recovered['report']['recovery'] = True
    recovered['report']['coverage'] = {'pending_candidates': 5}
    write_private_json(tmp_path/'recovery-ready.json', recovered)
    assert scheduler.needs_recovery(tmp_path, late, schedule)
    recovered['report']['coverage'] = {'pending_candidates': 0}
    write_private_json(tmp_path/'recovery-ready.json', recovered)
    assert not scheduler.needs_recovery(tmp_path, late, schedule)


async def test_recovery_sends_first_partial_then_continues_analysis(tmp_path, monkeypatch):
    late = NOW + timedelta(minutes=45)
    schedule = session_schedule(late)
    first = artifact(NOW)['report']
    first.update(schedule=schedule, recovery=True, testing=False,
                 information_cutoff=late.isoformat(), generated_at=late.isoformat(),
                 stocks=[{'symbol': 'TEST'}], coverage={'pending_candidates': 2, 'source_incomplete': False})
    final = copy.deepcopy(first)
    final['coverage'] = {'pending_candidates': 0, 'source_incomplete': False}
    current = [late]

    class Clock:
        @staticmethod
        def now(tz):
            return current[0]

    monkeypatch.setattr(scheduler, 'datetime', Clock)
    monkeypatch.setattr(scheduler, 'ROOT', tmp_path)
    monkeypatch.setattr(scheduler, 'load_connection', lambda path: {'us_schedule_enabled': True})
    prepare = AsyncMock(side_effect=[{'report': first}, {'report': final}])
    async def sent(config, directory, now, schedule, **kwargs):
        suffix = 'catchup' if kwargs.get('catchup') else 'recovery'
        write_private_json(directory / f"delivery-us-{schedule['date']}-{suffix}.json", {'status': 'SENT'})
        return 'SENT'

    send = AsyncMock(side_effect=sent)
    monkeypatch.setattr(scheduler, 'prepare_us', prepare)
    monkeypatch.setattr(scheduler, 'deliver_us', send)

    def wrapped(report):
        value = artifact(NOW)
        value.update(report=report, information_cutoff=late.isoformat(), generated_at=late.isoformat())
        return value

    monkeypatch.setattr(scheduler, 'artifact_for', wrapped)
    monkeypatch.setattr(scheduler, 'build_followup', lambda *args: None)
    await scheduler.run('recover')
    assert prepare.await_count == 1 and send.await_count == 1
    assert send.await_args.kwargs['catchup'] is True
    day = tmp_path / 'data/briefings/us/2026-09-30'
    assert read_json(day / 'recovery-completed.json')['status'] == 'PARTIAL_READY'
    assert scheduler.needs_recovery(day, late, schedule)
    current[0] += timedelta(seconds=1)
    await scheduler.run('recover')
    assert prepare.await_count == 2 and send.await_count == 1
    assert read_json(day / 'recovery-completed.json')['status'] == 'READY'
    assert not scheduler.needs_recovery(day, current[0], schedule)
    assert read_json(day / 'catchup-ready.json')['report']['coverage']['pending_candidates'] == 2


@pytest.mark.parametrize('initial_suffix', ['preopen', 'catchup'])
async def test_partial_recovery_sends_only_new_followup_after_preopen(tmp_path, monkeypatch, initial_suffix):
    late = NOW + timedelta(minutes=45)
    schedule = session_schedule(late)
    day = tmp_path / 'data/briefings/us' / schedule['date']
    write_private_json(day / f"delivery-us-{schedule['date']}-{initial_suffix}.json", {'status': 'SENT'})
    report = {'schedule': schedule, 'date': schedule['date'], 'recovery': True,
              'testing': False, 'stocks': [{'symbol': 'NEW'}],
              'coverage': {'reviewed_count': 2, 'pending_candidates': 20, 'source_incomplete': True}}

    class Clock:
        @staticmethod
        def now(tz):
            return late

    monkeypatch.setattr(scheduler, 'datetime', Clock)
    monkeypatch.setattr(scheduler, 'ROOT', tmp_path)
    monkeypatch.setattr(scheduler, 'load_connection', lambda path: {'us_schedule_enabled': True})
    monkeypatch.setattr(scheduler, 'prepare_us', AsyncMock(return_value={'report': report}))
    monkeypatch.setattr(scheduler, 'artifact_for', lambda value: {
        **artifact(NOW), 'report': value, 'date': schedule['date']})
    monkeypatch.setattr(scheduler, 'validate_us_artifact', lambda *args, **kwargs: ['page'])
    followup = {**artifact(NOW), 'report': {**report, 'followup': True}, 'date': schedule['date']}
    monkeypatch.setattr(scheduler, 'build_followup', lambda *args: followup)
    send = AsyncMock(return_value='SENT')
    monkeypatch.setattr(scheduler, 'deliver_us', send)
    await scheduler.run('recover')
    assert read_json(day / 'recovery-ready.json')['report']['followup'] is True
    send.assert_awaited_once()
    assert send.await_args.kwargs['recovery'] is True
    assert read_json(day / 'recovery-completed.json')['status'] == 'PARTIAL_READY'


async def test_tick_does_not_resume_previous_us_session_after_midnight(tmp_path, monkeypatch):
    now = datetime(2026, 10, 1, 14, tzinfo=KST)
    old = tmp_path / 'data/briefings/us/2026-09-30'
    write_private_json(old / 'analysis-pending.json', {'date': '2026-09-30'})
    monkeypatch.setattr(scheduler, 'datetime', SimpleNamespace(now=lambda _: now))
    monkeypatch.setattr(scheduler, 'ROOT', tmp_path)
    monkeypatch.setattr(scheduler, 'load_connection', lambda path: {'us_schedule_enabled': True})
    prepare, send = AsyncMock(), AsyncMock()
    monkeypatch.setattr(scheduler, 'prepare_us', prepare)
    monkeypatch.setattr(scheduler, 'deliver_us', send)
    await scheduler.run('tick')
    prepare.assert_not_awaited()
    send.assert_not_awaited()
    assert (old / 'analysis-pending.json').exists()


async def test_real_recovery_has_own_receipt_and_is_never_a_test_or_duplicate(tmp_path):
    late = NOW+timedelta(minutes=45)
    schedule = session_schedule(late)
    value = artifact(NOW)
    value['report']['recovery'] = True
    value['information_cutoff'] = late.isoformat()
    value['generated_at'] = late.isoformat()
    write_private_json(tmp_path/'recovery-ready.json', value)
    write_private_json(tmp_path/'delivery-us-2026-09-30-preopen.json', {'status': 'SENT'})
    with pytest.raises(ValueError, match='RECOVERY_MODE'):
        validate_us_artifact(value, late, schedule)
    posted = []
    def handler(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'guild_id':config()['guild_id'], 'type':0})
        posted.append(json.loads(request.content)['content'])
        return success()
    async with httpx.AsyncClient(base_url='https://discord.com', transport=httpx.MockTransport(handler)) as http:
        assert await deliver_us(config(),tmp_path,late,schedule,recovery=True,http=http) == 'SENT'
        assert await deliver_us(config(),tmp_path,late,schedule,recovery=True,http=http) == 'SENT'
    assert len(posted)==1 and '연결 시험' not in posted[0]
    receipt=read_json(tmp_path/'delivery-us-2026-09-30-recovery.json')
    assert receipt['status']=='SENT'


async def test_catchup_resumes_frozen_pages_without_consuming_followup_receipt(tmp_path):
    late = NOW + timedelta(minutes=45)
    schedule = session_schedule(late)
    value = artifact(NOW)
    value['report'].update(recovery=True, stocks=[{'symbol': 'TEST'}],
                           coverage={'reviewed_count': 1, 'pending_candidates': 20})
    write_private_json(tmp_path / 'catchup-ready.json', value)
    posted = []

    def handler(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'guild_id': config()['guild_id'], 'type': 0})
        posted.append(json.loads(request.content)['content'])
        return httpx.Response(403) if len(posted) == 1 else success()

    async with httpx.AsyncClient(base_url='https://discord.com', transport=httpx.MockTransport(handler)) as http:
        assert await deliver_us(config(), tmp_path, late, schedule, recovery=True, catchup=True, http=http) == 'REJECTED'
        (tmp_path / 'catchup-ready.json').unlink()
        assert await deliver_us(config(), tmp_path, late, schedule, recovery=True, catchup=True, http=http) == 'SENT'
        assert await deliver_us(config(), tmp_path, late, schedule, recovery=True, catchup=True, http=http) == 'SENT'
    assert posted == ['미국 브리핑', '미국 브리핑']
    assert not (tmp_path / 'delivery-us-2026-09-30-recovery.json').exists()
    assert scheduler.needs_recovery(tmp_path, late, schedule)


async def test_sent_followup_does_not_block_remaining_research(tmp_path, monkeypatch):
    late = NOW + timedelta(minutes=45)
    schedule = session_schedule(late)
    day = tmp_path / 'data/briefings/us' / schedule['date']
    value = artifact(NOW)
    value['report'].update(recovery=True, followup=True, stocks=[{'symbol': 'TEST'}],
                           coverage={'reviewed_count': 1, 'pending_candidates': 20})
    write_private_json(day / 'recovery-ready.json', value)
    write_private_json(day / f"delivery-us-{schedule['date']}-recovery.json", {'status': 'SENT'})

    class Clock:
        @staticmethod
        def now(tz):
            return late

    monkeypatch.setattr(scheduler, 'datetime', Clock)
    monkeypatch.setattr(scheduler, 'ROOT', tmp_path)
    monkeypatch.setattr(scheduler, 'load_connection', lambda path: {'us_schedule_enabled': True})
    final = copy.deepcopy(value)
    final['report'].update(followup=False, coverage={'reviewed_count': 21, 'pending_candidates': 0})
    prepare = AsyncMock(return_value=final)
    send = AsyncMock()
    monkeypatch.setattr(scheduler, 'prepare_us', prepare)
    monkeypatch.setattr(scheduler, 'deliver_us', send)
    monkeypatch.setattr(scheduler, 'artifact_for', lambda report: {**final, 'report': report})
    await scheduler.run('recover')
    prepare.assert_awaited_once()
    send.assert_not_awaited()
    assert not scheduler.needs_recovery(day, late, schedule)


@pytest.mark.parametrize('content,accepted', [('body', True), ('different body', False)])
async def test_discord_edge_whitespace_normalization_does_not_break_receipt_matching(content, accepted):
    from backend.app.us_discord_delivery import reconcile
    row = {'nonce':'123', 'content':'\nbody\n'}
    message={'nonce':'123','content':content,'channel_id':config()['us_channel_id'],
             'author':{'id':config()['application_id']},'id':'987'}
    async with httpx.AsyncClient(base_url='https://discord.com', transport=httpx.MockTransport(
        lambda r:httpx.Response(200,json=[message]))) as http:
        assert await reconcile(http,config(),row) is accepted


async def test_payload_is_trimmed_before_frozen_receipt(tmp_path):
    seen=[]
    def handler(request):
        seen.append(json.loads(request.content)['content'])
        return success()
    async with httpx.AsyncClient(base_url='https://discord.com',transport=httpx.MockTransport(handler)) as http:
        assert await send(http,tmp_path/'receipt.json',['\nbody\n'],[NOW]) == 'SENT'
    assert seen == ['body']
    assert read_json(tmp_path/'receipt.json')['pages'][0]['content']=='body'
