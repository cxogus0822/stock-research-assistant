import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from backend.app import analysis_http as adapter
from backend.app import analysis_provider as config
from backend.app import briefing_ai as ai
from backend.app import briefing_runtime as runtime
from backend.app.discord_commands import read_json

SCHEMA = ai.object_schema({'answer': {'type': 'string', 'minLength': 2, 'maxLength': 4}})


def setup_provider(monkeypatch, tmp_path, provider='anthropic', handler=None):
    settings = config.AnalysisSettings(provider, 'test-model', '', 1024, 'SECRET-KEY')
    for module in (config, ai, runtime):
        monkeypatch.setattr(module, 'SETTINGS', settings)
    monkeypatch.setattr(ai, 'BRIEFING_MODEL', settings.model)
    monkeypatch.setattr(ai, 'BRIEFING_EFFORT', settings.effort)
    monkeypatch.setattr(ai, 'BRIEFING_PROFILE', settings.profile)
    monkeypatch.setattr(ai, 'ROOT', tmp_path)
    (tmp_path / 'deploy').mkdir(exist_ok=True)
    (tmp_path / 'deploy/briefing-ai-instructions.md').write_text('POLICY')
    client = httpx.AsyncClient
    monkeypatch.setattr(adapter.httpx, 'AsyncClient', lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handler)))
    return settings


def response(provider, text='{"answer":"ok"}'):
    if provider == 'anthropic':
        return {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': text}],
                'usage': {'input_tokens': 10, 'output_tokens': 5, 'cache_read_input_tokens': 3}}
    return {'status': 'completed', 'output': [{'type': 'message', 'content': [
        {'type': 'output_text', 'text': text}]}], 'usage': {'input_tokens': 13, 'output_tokens': 5}}


def test_settings_defaults_file_env_precedence_and_no_secret_repr(tmp_path):
    assert config.load_settings(tmp_path, {}).profile == config.AnalysisSettings().profile
    (tmp_path / '.env.analysis').write_text('ANALYSIS_PROVIDER=anthropic\nANALYSIS_MODEL=claude-test\nANTHROPIC_API_KEY=secret\n')
    settings = config.load_settings(tmp_path, {'ANALYSIS_MODEL': 'chosen-model'})
    assert settings.model == 'chosen-model' and settings.effort == ''
    assert 'secret' not in repr(settings) and 'secret' not in json.dumps(settings.profile)
    for values in ({'ANALYSIS_PROVIDER': 'unknown'}, {'ANALYSIS_PROVIDER': 'openai', 'ANALYSIS_MODEL': ''},
                   {'ANALYSIS_MAX_OUTPUT_TOKENS': '0'}, {'ANALYSIS_EFFORT': 'bogus'}):
        with pytest.raises(ValueError, match='AI_'):
            config.load_settings(tmp_path, values)


@pytest.mark.parametrize('provider', ['openai', 'anthropic'])
async def test_request_contract_usage_no_tools_and_no_secret_logs(monkeypatch, tmp_path, provider):
    seen = []
    def handler(request):
        seen.append(request)
        body = json.loads(request.content)
        assert 'tools' not in body
        assert body.get('system', body.get('instructions')) == 'POLICY'
        fmt = body['output_config']['format'] if provider == 'anthropic' else body['text']['format']
        assert 'maxLength' not in fmt['schema']['properties']['answer']
        return httpx.Response(200, json=response(provider))
    setup_provider(monkeypatch, tmp_path, provider, handler)
    assert await ai.analyze_json('PRIVATE PROMPT', SCHEMA) == {'answer': 'ok'}
    assert len(seen) == 1
    assert seen[0].url.host == ('api.openai.com' if provider == 'openai' else 'api.anthropic.com')
    records = [read_json(p) for p in (tmp_path / 'data/briefings/ai-calls').glob('*/*.json')]
    assert records[0]['provider'] == provider and records[0]['usage']['input_tokens'] == 13
    assert records[0]['status'] == 'SUCCEEDED'
    assert 'SECRET-KEY' not in json.dumps(records) and 'PRIVATE PROMPT' not in json.dumps(records)


@pytest.mark.parametrize('provider', ['openai', 'anthropic'])
@pytest.mark.parametrize('text,code', [('{"answer":"too long"}', 'AI_SCHEMA_INVALID'),
    ('{"wrong":"ok"}', 'AI_SCHEMA_INVALID'), ('{"answer":"ok","extra":1}', 'AI_SCHEMA_INVALID'),
    ('[]', 'AI_INVALID_JSON'), ('broken', 'AI_INVALID_JSON')])
async def test_malformed_and_schema_violations_fail_closed(monkeypatch, tmp_path, provider, text, code):
    setup_provider(monkeypatch, tmp_path, provider,
                   lambda req: httpx.Response(200, json=response(provider, text)))
    with pytest.raises(ai.BriefingAIError, match=code):
        await ai.analyze_json('input', SCHEMA)


@pytest.mark.parametrize('status,code', [(401,'AI_AUTH_REQUIRED'), (429,'AI_RATE_LIMIT'),
    (400,'AI_REQUEST_REJECTED'), (404,'AI_MODEL_UNAVAILABLE'), (503,'AI_NETWORK_ERROR')])
async def test_http_failures_redacted_and_auth_cooldown(monkeypatch, tmp_path, status, code):
    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(status, text='SECRET-KEY PRIVATE PROMPT')
    setup_provider(monkeypatch, tmp_path, handler=handler)
    with pytest.raises(ai.BriefingAIError, match=code):
        await ai.analyze_json('PRIVATE PROMPT', SCHEMA)
    if status in (401, 429):
        with pytest.raises(ai.BriefingAIError, match='AI_RETRY_DEFERRED'):
            await ai.analyze_json('PRIVATE PROMPT', SCHEMA)
        assert len(calls) == 1
    for p in (tmp_path / 'data').rglob('*.json'):
        assert 'SECRET-KEY' not in p.read_text() and 'PRIVATE PROMPT' not in p.read_text()


@pytest.mark.parametrize('provider', ['openai', 'anthropic'])
async def test_truncated_and_tool_responses_rejected(monkeypatch, tmp_path, provider):
    payload = response(provider)
    payload['status' if provider == 'openai' else 'stop_reason'] = 'incomplete'
    setup_provider(monkeypatch, tmp_path, provider, lambda req: httpx.Response(200, json=payload))
    with pytest.raises(ai.BriefingAIError, match='AI_INCOMPLETE_RESPONSE'):
        await ai.analyze_json('input', SCHEMA)
    payload.update(response(provider))
    payload['output' if provider == 'openai' else 'content'] = [{'type': 'tool_use'}]
    with pytest.raises(ai.BriefingAIError, match='AI_UNEXPECTED_TOOL_USE'):
        await ai.analyze_json('input', SCHEMA)


async def test_timeout_and_cancellation(monkeypatch, tmp_path):
    async def handler(req):
        await asyncio.sleep(10)
    setup_provider(monkeypatch, tmp_path, handler=handler)
    with pytest.raises(ai.BriefingAIError, match='AI_TIMEOUT'):
        await ai.analyze_json('input', SCHEMA, timeout=.01)
    task = asyncio.create_task(ai.analyze_json('input', SCHEMA))
    await asyncio.sleep(.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    statuses = {read_json(p)['status'] for p in (tmp_path / 'data/briefings/ai-calls').glob('*/*.json')}
    assert statuses == {'FAILED', 'CANCELLED'}


def test_profile_changes_invalidate_retry_and_isolate_health(monkeypatch, tmp_path):
    initial = config.AnalysisSettings()
    monkeypatch.setattr(runtime, 'SETTINGS', initial)
    runtime.record_failure(tmp_path, ValueError('AI_AUTH_REQUIRED'))
    assert not runtime.retry_due(tmp_path)
    changed = replace(initial, provider='anthropic')
    monkeypatch.setattr(runtime, 'SETTINGS', changed)
    monkeypatch.setattr(config, 'SETTINGS', changed)
    assert runtime.retry_due(tmp_path)
    assert config.health_directory(tmp_path).name == changed.identity
    assert initial.identity != changed.identity


async def test_provider_switch_with_same_model_invalidates_screening_cache(monkeypatch, tmp_path):
    from backend.app import morning_screening as screen
    calls = []
    async def analyze(*args, **kwargs):
        calls.append(True)
        return {'answer': 'ok'}
    async def run():
        return await screen.audited_call('input', SCHEMA, lambda r: r, tmp_path / 'result.json', analyze=analyze)
    await run()
    await run()
    assert len(calls) == 1
    monkeypatch.setattr(screen, 'ANALYSIS_SETTINGS', replace(screen.ANALYSIS_SETTINGS, provider='anthropic'))
    await run()
    assert len(calls) == 2


def test_provider_switch_keeps_sources_but_rebuilds_checkpoint(monkeypatch, tmp_path):
    from backend.app import morning_checkpoint as checkpoint
    from tests.test_morning_checkpoint import seed
    seed(tmp_path, 'DETAILS')
    assert checkpoint.load_checkpoint(tmp_path, '2026-10-01')['stage'] == 'DETAILS'
    monkeypatch.setattr(checkpoint, 'ANALYSIS_SETTINGS', replace(checkpoint.ANALYSIS_SETTINGS, provider='openai'))
    assert checkpoint.load_checkpoint(tmp_path, '2026-10-01')['stage'] == 'SOURCES'


async def test_missing_api_key_does_not_send_and_new_key_bypasses_auth_wait(monkeypatch, tmp_path):
    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(200, json=response('anthropic'))
    settings = setup_provider(monkeypatch, tmp_path, handler=handler)
    for module in (ai, config, runtime):
        monkeypatch.setattr(module, 'SETTINGS', replace(settings, api_key=''))
    with pytest.raises(ai.BriefingAIError, match='AI_AUTH_REQUIRED'):
        await ai.analyze_json('input', SCHEMA)
    assert not calls
    for module in (ai, config, runtime):
        monkeypatch.setattr(module, 'SETTINGS', settings)
    assert await ai.analyze_json('input', SCHEMA) == {'answer': 'ok'}
    assert len(calls) == 1


async def test_refusal_fails_and_usage_summary_separates_api(monkeypatch, tmp_path):
    from scripts.briefing_usage import summarize
    data = response('openai')
    data['output'][0]['content'] = [{'type': 'refusal', 'refusal': 'private'}]
    setup_provider(monkeypatch, tmp_path, 'openai', lambda req: httpx.Response(200, json=data))
    with pytest.raises(ai.BriefingAIError, match='AI_REFUSED'):
        await ai.analyze_json('input', SCHEMA)
    day = next((tmp_path / 'data/briefings/ai-calls').iterdir()).name
    summary = summarize(day, root=tmp_path)['markets']['OTHER']
    assert summary['api_calls'] == 1 and summary['cli_calls'] == 0
    assert summary['providers'] == {'openai/test-model': 1}
