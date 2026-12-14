"""Regression coverage for interrupted 2026-10-01 preparation."""
import asyncio
from datetime import datetime

import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import KST
from backend.app.morning_checkpoint import STAGES, load_checkpoint, resumable_run, save_checkpoint

CUTOFF = '2026-10-01T06:30:00+09:00'


def seed(path, stage='SOURCES'):
    path.mkdir(parents=True, exist_ok=True)
    for name in STAGES[stage]:
        write_private_json(path / name, {'test': name})
    save_checkpoint(path, stage, CUTOFF)


def test_resume_selects_same_day_unfinished_run_and_rejects_input_changes(tmp_path):
    day = tmp_path / '2026-10-01'
    seed(day / '063000')
    seed(day / '064000-test')
    seed(day / '065000')
    write_private_json(day / '065000/ready.json', {'status': 'READY'})
    assert resumable_run(day).name == '063000'
    assert resumable_run(day, testing=True).name == '064000-test'
    with pytest.raises(ValueError, match='INVALID'):
        load_checkpoint(day / '063000', '2026-10-02')
    write_private_json(day / '063000/news.json', {'changed': True})
    with pytest.raises(ValueError, match='INPUT_CHANGED'):
        resumable_run(day)


def test_old_effort_checkpoint_restarts_screening_from_saved_sources(tmp_path):
    work = tmp_path / '2026-10-01' / '063000'
    seed(work, 'DETAILS')
    saved = read_json(work / 'prepare-checkpoint.json')
    saved['analysis_effort'] = 'medium'
    write_private_json(work / 'prepare-checkpoint.json', saved)
    checkpoint = load_checkpoint(work, '2026-10-01')
    assert checkpoint['stage'] == 'SOURCES'
    assert checkpoint['information_cutoff'] == CUTOFF


@pytest.mark.asyncio
async def test_entrypoint_resumes_instead_of_creating_new_work(tmp_path, monkeypatch):
    import scripts.morning_briefing as entry
    now = datetime(2026, 10, 1, 7, 1, tzinfo=KST)
    work = tmp_path / 'data/briefings/morning/2026-10-01/063000'
    seed(work)
    monkeypatch.setattr(entry, 'ROOT', tmp_path)
    monkeypatch.setattr(entry, 'now_kst', lambda: now)
    monkeypatch.setattr(entry, 'load_connection', lambda _: {'schedule_enabled': True})
    async def prepare(root, directory, **kwargs):
        assert directory == work
        return {'status': 'READY', 'pages': ['완료']}
    monkeypatch.setattr(entry, 'timed_prepare', prepare)
    await entry.run('prepare')
    assert read_json(work.parent / 'ready.json')['status'] == 'READY'
    assert [p for p in work.parent.iterdir() if p.is_dir()] == [work]


@pytest.mark.asyncio
async def test_entrypoint_starts_new_morning_at_five(tmp_path, monkeypatch):
    import scripts.morning_briefing as entry

    now = datetime(2026, 10, 2, 5, tzinfo=KST)
    monkeypatch.setattr(entry, 'ROOT', tmp_path)
    monkeypatch.setattr(entry, 'now_kst', lambda: now)
    monkeypatch.setattr(entry, 'load_connection', lambda _: {'schedule_enabled': True})
    prepared = []

    async def prepare(root, directory, **kwargs):
        prepared.append(directory)
        return {'status': 'READY', 'pages': ['완료']}

    monkeypatch.setattr(entry, 'timed_prepare', prepare)
    await entry.run('prepare')
    day = tmp_path / 'data/briefings/morning/2026-10-02'
    assert len(prepared) == 1 and prepared[0].parent == day
    assert read_json(day / 'preparation-pending.json')['information_cutoff'] == now.isoformat()


@pytest.mark.asyncio
async def test_budget_expiry_is_distinct_from_individual_ai_timeout(tmp_path, monkeypatch):
    import backend.app.morning_briefing as morning
    async def prepare(*args, **kwargs):
        return None
    async def expired(coroutine, **kwargs):
        coroutine.close()
        raise TimeoutError
    monkeypatch.setattr(morning, 'prepare_morning', prepare)
    monkeypatch.setattr(morning.asyncio, 'wait_for', expired)
    with pytest.raises(TimeoutError):
        await morning.timed_prepare(tmp_path, tmp_path, testing=True)
    assert read_json(tmp_path / 'state.json')['error_code'] == 'PREPARATION_BUDGET_EXCEEDED'


@pytest.mark.asyncio
async def test_ai_cancellation_kills_child_and_preserves_cancellation(monkeypatch, tmp_path):
    import backend.app.briefing_ai as ai
    started, waited, killed, launched = asyncio.Event(), [], [], []
    stopped = asyncio.Event()
    monkeypatch.setattr(ai, 'ROOT', tmp_path)
    class Process:
        pid = 123456
        returncode = None
        async def communicate(self, content):
            started.set()
            await stopped.wait()
            self.returncode = -9
            waited.append(True)
            return b'', b''
        async def wait(self):
            waited.append(True)
    async def spawn(*args, **kwargs):
        launched.append(args)
        return Process()
    monkeypatch.setattr(ai.asyncio, 'create_subprocess_exec', spawn)
    def kill(pid, sig):
        killed.append(pid)
        stopped.set()
    monkeypatch.setattr(ai.os, 'killpg', kill)
    task = asyncio.create_task(ai.analyze_json('test', {}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed == [123456] and waited == [True]
    assert launched[0][launched[0].index('--model') + 1] == 'gpt-6-sol'
    assert 'model_reasoning_effort="high"' in launched[0]


def test_company_inputs_keep_all_direct_evidence_and_screened_macro_risks():
    from backend.app.morning_briefing import analysis_prompt, attach_company_news
    packets = [{'code': c, 'financials': []} for c in ('123456', '654321')]
    articles = [{'id': 'news-a', 'company_codes': ['123456'], 'text': 'A의 호재'},
                {'id': 'news-b', 'company_codes': ['654321'], 'text': 'B의 악재'},
                {'id': 'news-m', 'company_codes': [], 'text': '거시 악재 원문'}]
    reviews = [{'source_id': 'news-m', 'decision': 'RISK', 'companies': [], 'reason': '시장 공통 위험'}]
    attach_company_news(packets, {'articles': articles}, reviews)
    assert [n['id'] for n in packets[0]['news_originals']] == ['news-a']
    assert [n['id'] for n in packets[1]['news_originals']] == ['news-b']
    assert all(p['market_context_reviews'] == reviews for p in packets)
    prompt = analysis_prompt(packets, CUTOFF)
    assert prompt.count('시장 공통 위험') == 1
    assert 'A의 호재' in prompt and 'B의 악재' in prompt


@pytest.mark.asyncio
async def test_ranking_cache_requires_identical_prompt_schema_and_valid_rows(tmp_path, monkeypatch):
    from backend.app.morning_screening import RANK_SCHEMA, audited_call, validate_ranking
    group = [{'code': '123456', 'name': '시험'}]
    response = {'candidates': [{**group[0], 'priority': 50, 'decision': 'REVIEW', 'reason': '검토'}]}
    calls = []
    async def analyze(*args, **kwargs):
        calls.append(True)
        return response
    async def run(prompt):
        return await audited_call(prompt, RANK_SCHEMA, lambda r: validate_ranking(r, group),
                                  tmp_path / 'ranking.json', analyze=analyze)
    await run('original')
    await run('original')
    assert len(calls) == 1
    await run('changed evidence')
    assert len(calls) == 2
    cache = read_json(tmp_path / 'ranking-cache.json')
    cache['response']['candidates'] = []
    write_private_json(tmp_path / 'ranking-cache.json', cache)
    await run('changed evidence')
    assert len(calls) == 3
    monkeypatch.setattr('backend.app.morning_screening.BRIEFING_MODEL', 'previous-model')
    await run('changed evidence')
    assert len(calls) == 4
    monkeypatch.setattr('backend.app.morning_screening.BRIEFING_EFFORT', 'medium')
    await run('changed evidence')
    assert len(calls) == 5
