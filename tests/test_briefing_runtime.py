import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from backend.app import briefing_ai as ai
from backend.app import briefing_runtime as runtime
from backend.app.discord_commands import read_json, write_private_json


def fake_cli(monkeypatch, tmp_path, *, output=None, stderr=b'', code=0, result='{"ok":true}'):
    calls = []
    monkeypatch.setattr(ai, 'ROOT', tmp_path)

    async def spawn(*args, **kwargs):
        calls.append(args)
        if result is not None:
            Path(args[args.index('-o') + 1]).write_text(result)

        class Process:
            pid = 123
            returncode = code

            async def communicate(self, content):
                return output or b'', stderr

        return Process()

    monkeypatch.setattr(ai.asyncio, 'create_subprocess_exec', spawn)
    return calls


def logs(tmp_path):
    return [read_json(p) for p in (tmp_path / 'data/briefings/ai-calls').glob('*/*.json')]


async def test_success_records_usage_and_context_without_prompt_or_credentials(tmp_path, monkeypatch):
    output = json.dumps({'type': 'turn.completed', 'usage': {
        'input_tokens': 123, 'cached_input_tokens': 45, 'output_tokens': 67, 'untrusted': 'SECRET'}}).encode()
    fake_cli(monkeypatch, tmp_path, output=output, stderr=b'Bearer SECRET token=HIDDEN')
    with runtime.briefing_context(root=tmp_path, market='KR', date='2026-11-02', stage='source_screening', batch='batch-1'):
        assert await ai.analyze_json('PRIVATE PROMPT', {}) == {'ok': True}
    record = logs(tmp_path)[0]
    assert record['status'] == 'SUCCEEDED' and record['model'] == 'gpt-6-sol' and record['effort'] == 'high'
    assert record['usage'] == {'input_tokens': 123, 'cached_input_tokens': 45, 'output_tokens': 67}
    assert record['stage'] == 'source_screening' and record['batch'] == 'batch-1'
    assert all(secret not in json.dumps(record) for secret in ['PRIVATE PROMPT', 'SECRET', 'HIDDEN'])
    path = next((tmp_path / 'data/briefings/ai-calls').glob('*/*.json'))
    assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize('message,expected', [
    ('401 Unauthorized refresh_token=SECRET', 'AI_AUTH_REQUIRED'),
    ('You have hit your usage limit', 'AI_USAGE_LIMIT'),
    ('429 Too many requests', 'AI_RATE_LIMIT'),
    ('Invalid schema for response_format', 'AI_SCHEMA_REJECTED'),
    ('Model test is not supported', 'AI_MODEL_UNAVAILABLE'),
    ('stream disconnected before completion', 'AI_NETWORK_ERROR'),
    ('INFO logging enabled; unexpected response', 'AI_CLI_RESPONSE_FAILED'),
])
async def test_provider_errors_are_classified_and_preserved(tmp_path, monkeypatch, message, expected):
    fake_cli(monkeypatch, tmp_path, stderr=message.encode(), code=1, result=None)
    with pytest.raises(ai.BriefingAIError, match=expected) as failure:
        await ai.analyze_json('input', {})
    record = logs(tmp_path)[0]
    assert record['error_code'] == expected and record['status'] == 'FAILED'
    assert record['request_id'] == failure.value.request_id
    assert record['usage'] is None and record['usage_available'] is False
    assert 'SECRET' not in json.dumps(record)


async def test_auth_cooldown_blocks_further_processes_and_new_login_allows_recovery(tmp_path, monkeypatch):
    revision = ['before']
    monkeypatch.setattr(runtime, 'auth_revision', lambda: revision[0])
    calls = fake_cli(monkeypatch, tmp_path, stderr=b'401 unauthorized', code=1, result=None)
    with pytest.raises(ai.BriefingAIError, match='AI_AUTH_REQUIRED'):
        await ai.analyze_json('input', {})
    for _ in range(3):
        with pytest.raises(ai.BriefingAIError, match='AI_RETRY_DEFERRED'):
            await ai.analyze_json('input', {})
    assert len(calls) == 1
    assert len(list((tmp_path / 'data/briefings/ai-health/failure-history').glob('*.json'))) == 1
    revision[0] = 'new-login'
    calls = fake_cli(monkeypatch, tmp_path)
    await ai.analyze_json('input', {})
    assert len(calls) == 1
    assert read_json(tmp_path / 'data/briefings/ai-health/retry-state.json')['status'] == 'READY'


async def test_invalid_json_and_tool_use_are_logged_without_publishing(tmp_path, monkeypatch):
    fake_cli(monkeypatch, tmp_path, result='invalid')
    with pytest.raises(ai.BriefingAIError, match='AI_INVALID_JSON'):
        await ai.analyze_json('input', {})
    fake_cli(monkeypatch, tmp_path, output=b'{"type":"item.completed","item":{"type":"command_execution"}}')
    with pytest.raises(ai.BriefingAIError, match='AI_UNEXPECTED_TOOL_USE'):
        await ai.analyze_json('input', {})
    assert {r['error_code'] for r in logs(tmp_path)} == {'AI_INVALID_JSON', 'AI_UNEXPECTED_TOOL_USE'}


async def test_timeout_kills_child_and_logs_unknown_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(ai, 'ROOT', tmp_path)
    stopped, kills = asyncio.Event(), []

    class Process:
        pid = 456
        returncode = None

        async def communicate(self, content):
            await stopped.wait()
            self.returncode = -9
            return b'', b''

    async def spawn(*args, **kwargs):
        return Process()

    def kill(pid, sig):
        kills.append(pid)
        stopped.set()

    monkeypatch.setattr(ai.asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(ai.os, 'killpg', kill)
    with pytest.raises(ai.BriefingAIError, match='AI_TIMEOUT'):
        await ai.analyze_json('input', {}, timeout=0.01)
    assert kills == [456]
    assert logs(tmp_path)[0]['error_code'] == 'AI_TIMEOUT'


def test_job_backoff_survives_timer_retries_and_keeps_failure_history(tmp_path):
    at = datetime(2026, 11, 2, 5, tzinfo=runtime.KST)
    for expected in (300, 600, 1200, 2400, 4800, 9600, 19200, 21600, 21600):
        try:
            raise ValueError('SCREEN_REPAIR_FAILED')
        except ValueError as exc:
            state = runtime.record_failure(tmp_path, exc, at=at)
        due = datetime.fromisoformat(state['next_attempt_at'])
        assert (due - at).total_seconds() == expected
        assert not runtime.retry_due(tmp_path, due - timedelta(seconds=1))
        assert runtime.retry_due(tmp_path, due)
        assert state['trace'][-1]['function'] == 'test_job_backoff_survives_timer_retries_and_keeps_failure_history'
        at = due
    assert len(list((tmp_path / 'failure-history').glob('*.json'))) == 9
    runtime.record_success(tmp_path, at=at)
    assert runtime.retry_due(tmp_path, at)


async def test_sibling_batches_finish_and_cache_despite_one_failure():
    completed = []

    async def fail():
        raise ValueError('ONE_BATCH_FAILED')

    async def finish():
        await asyncio.sleep(0.01)
        completed.append(True)
        return 'saved'

    with pytest.raises(ValueError, match='ONE_BATCH_FAILED'):
        await runtime.gather_completed([asyncio.create_task(fail()), asyncio.create_task(finish())])
    assert completed == [True]


async def test_morning_timer_does_not_start_analysis_during_backoff(tmp_path, monkeypatch):
    from scripts import morning_briefing as scheduler
    at = datetime(2026, 11, 2, 6, tzinfo=runtime.KST)
    day = tmp_path / 'data/briefings/morning/2026-11-02'
    runtime.record_failure(day, ValueError('SCREEN_REPAIR_FAILED'), at=at)
    monkeypatch.setattr(scheduler, 'ROOT', tmp_path)
    monkeypatch.setattr(scheduler, 'now_kst', lambda: at + timedelta(minutes=1))
    monkeypatch.setattr(scheduler, 'load_connection', lambda p: {'schedule_enabled': True})
    monkeypatch.setattr(scheduler, 'resumable_run', lambda *a, **k: pytest.fail('Backoff should precede checkpoint/AI work'))
    await scheduler.run('prepare')


def test_source_cooldown_does_not_reopen_expired_session_or_lose_pending_state(tmp_path):
    from scripts import us_briefing as scheduler
    at = datetime(2026, 11, 2, 13, tzinfo=runtime.KST)
    schedule = {'date': '2026-10-30', 'is_session': True, 'send_at': '2026-10-30T22:00:00+09:00',
                'open_at': '2026-10-30T22:30:00+09:00'}
    write_private_json(tmp_path / 'analysis-pending.json', {'date': schedule['date']})
    runtime.record_success(tmp_path, at=at, source_pending=True)
    assert not scheduler.needs_recovery(tmp_path, at + timedelta(hours=5), schedule)
    assert runtime.retry_due(tmp_path, at + timedelta(hours=6))
    assert not scheduler.needs_recovery(tmp_path, at + timedelta(hours=6), schedule)
    assert (tmp_path / 'analysis-pending.json').exists()
