from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import discord
import pytest

from backend.app.discord_commands import read_json, write_private_json
from scripts.discord_bot import BriefingClient
from tests.test_discord_choices import files
from tests.test_discord_commands import interaction
from tests.test_us_manual_orders import NOW


def setup(tmp_path, market='US'):
    config, ctx, broker, service, choices = files(tmp_path)
    if market == 'US':
        report = dict(report_type='US_RESEARCH_V1', date=NOW.astimezone(ZoneInfo('America/New_York')).date().isoformat(),
                      generated_at=(NOW-timedelta(hours=3)).isoformat(), stocks=[dict(symbol='ETON', name='이턴', action='관찰',
                      plan=dict(currency='USD', basis_date='2026-09-28', status='WAIT', reason='추세 대기',
                                entry_low=57.32, entry_high=58.69, close=59.18, stop=53.16, resistance=62.91))])
        path = tmp_path/'discord/us-briefing.json'
    else:
        ctx['channel_id'] = config['channel_id']
        report = dict(report_type='RESEARCH_V1', as_of=NOW.date().isoformat(), decision_at=(NOW-timedelta(hours=3)).isoformat(),
                      all_rows=[dict(code='005930', name='삼성전자', analysis={'action':'관찰'},
                      entry_plan=dict(basis_date='2026-09-29', status='CONDITIONAL', entry_low=70000, entry_high=71000,
                                      close=72000, stop=68000, target=76000))])
        path = tmp_path/'discord/briefing.json'
    write_private_json(path, report)
    return config, ctx, choices, path


@pytest.mark.parametrize('market,code,expected', [('US','ETON','57.32'),('KR','005930','70000')])
def test_prices_have_basis_status_currency_and_non_entry_labels(tmp_path, market, code, expected):
    _, ctx, choices, _ = setup(tmp_path, market)
    values = choices.prices(ctx, '', code=code, now=NOW)
    assert len(values) == 5
    assert values[0][1] == expected and '진입 하한' in values[0][0]
    assert '추격 금지' in values[1][0]
    assert '현재가 아님' in values[2][0]
    assert all('매수가 아님' in label for label, _ in values[3:])
    assert all(('분석상 대기' if market == 'US' else '조건부') in label and '기준' in label for label, _ in values)
    assert all(('$' if market == 'US' else '원') in label for label, _ in values)
    assert choices.prices(ctx, expected, code=code, now=NOW)[0][1] == expected
    assert choices.prices(ctx, '손절', code=code, now=NOW)[0][1] == ('53.16' if market == 'US' else '68000')


@pytest.mark.parametrize('problem', ['stale','future','missing','invalid_tick','wrong_currency','unknown_stock','no_stock','unauthorized'])
def test_invalid_or_unavailable_reference_never_returns_a_numeric_suggestion(tmp_path, problem):
    _, ctx, choices, path = setup(tmp_path)
    report = read_json(path)
    code = 'ETON'
    if problem == 'stale':
        report['date'] = '2026-09-28'
    elif problem == 'future':
        report['generated_at'] = (NOW+timedelta(seconds=1)).isoformat()
    elif problem == 'missing':
        report['stocks'][0]['plan'] = {}
    elif problem == 'invalid_tick':
        for key in ('entry_low','entry_high','close','stop','resistance'):
            report['stocks'][0]['plan'][key] = 59.181
    elif problem == 'wrong_currency':
        report['stocks'][0]['plan']['currency'] = 'KRW'
    elif problem == 'unknown_stock':
        code = 'NVDA'
    elif problem == 'no_stock':
        code = None
    else:
        ctx['user_id'] = '1554000000000000099'
    write_private_json(path, report)
    values = choices.prices(ctx, '', code=code, now=NOW)
    if problem == 'unauthorized':
        assert values == []
    else:
        assert len(values) == 1 and values[0][1] == '참고가격없음'


@pytest.mark.parametrize('market,code,typed,expected', [
    ('US', 'ETON', '118', '118'), ('KR', '000660', '70000', '70000')])
def test_typed_valid_limit_remains_selectable_without_a_briefing_price(tmp_path, market, code, typed, expected):
    _, ctx, choices, _ = setup(tmp_path, market)
    rows = choices.prices(ctx, typed, code=code, now=NOW)
    assert rows == [(('$118.00' if market == 'US' else '70,000원')
                     + ' · 직접 입력한 지정가 · 참고가격 아님', expected)]
    assert choices.prices(ctx, '118.001', code=code, now=NOW)[0][1] == '참고가격없음'


def test_us_unfeatured_completed_analysis_price_is_available(tmp_path):
    _, ctx, choices, _ = setup(tmp_path)
    day = NOW.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    cache_name = 'analysis-' + 'a' * 64 + '.json'
    day_dir = tmp_path / 'briefings/us' / day
    write_private_json(day_dir / 'coverage-audit.json', {
        'stocks': {'ETON': {'status': 'ANALYZED_NOT_FEATURED', 'analysis_cache': cache_name}}})
    write_private_json(day_dir / 'research-cache' / cache_name, {
        'date': day, 'generated_at': (NOW - timedelta(minutes=1)).isoformat(),
        'packet': {'symbol': 'ETON', 'plan': {
            'currency': 'USD', 'basis_date': '2026-09-28', 'status': 'WAIT',
            'entry_low': 57.32, 'entry_high': 58.69, 'close': 59.18,
            'stop': 53.16, 'resistance': 62.91}},
        'response': {'stocks': [{'symbol': 'ETON', 'action': '관찰'}]}})
    rows = choices.prices(ctx, '', code='ETON', now=NOW)
    assert len(rows) == 5 and rows[0][1] == '57.32'
    assert choices.prices(ctx, '118', code='ETON', now=NOW)[0][1] == '118'


def test_exact_typed_price_precedes_similar_briefing_price(tmp_path):
    _, ctx, choices, path = setup(tmp_path)
    report = read_json(path)
    report['stocks'][0]['plan']['close'] = 118.64
    write_private_json(path, report)
    rows = choices.prices(ctx, '118', code='ETON', now=NOW)
    assert rows[0][1] == '118'
    assert rows[1][1] == '118.64'


@pytest.mark.asyncio
@pytest.mark.parametrize('command_name', ['매수검토'])
@pytest.mark.parametrize('market,code', [('US','ETON'),('KR','005930')])
async def test_actual_discord_price_callback_reads_selected_korean_named_option(tmp_path, command_name, market, code):
    config, ctx, choices, _ = setup(tmp_path, market)
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        # The service clock is fixed; the route must pass the namespace's selected code through.
        client.choices.prices = lambda context, current, *, code: choices.prices(context,current,code=code,now=NOW)
        cmd = client.tree.get_command(command_name, guild=client.target_guild)
        namespace = SimpleNamespace(**{'종목코드':code, '지정가':'', '수량':1})
        msg = interaction(ctx)
        msg.command = cmd
        msg.namespace = namespace
        msg.response.is_done = lambda:False
        msg.response.autocomplete = AsyncMock()
        await cmd._invoke_autocomplete(msg,'지정가',namespace)
        values = msg.response.autocomplete.call_args.args[0]
        assert len(values) == 5 and '진입 하한' in values[0].name
        opts = {o['name']:o for o in cmd.to_dict(client.tree)['options']}
        assert opts['지정가']['autocomplete'] is True
        assert opts['지정가']['type'] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('market,code,expected', [('US', 'ETON', '57.32'), ('KR', '005930', '70000')])
async def test_gateway_price_autocomplete_uses_selected_stock_in_both_channels(tmp_path, market, code, expected):
    config, ctx, choices, _ = setup(tmp_path, market)
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        client.choices.prices = lambda context, current, *, code: choices.prices(context, current, code=code, now=NOW)
        received = []

        class GatewayInteraction(SimpleNamespace):
            @property
            def namespace(self):
                return self._cs_namespace

        async def send(rows):
            received.extend(rows)

        msg = GatewayInteraction(
            application_id=int(ctx['application_id']), guild_id=int(ctx['guild_id']),
            channel_id=int(ctx['channel_id']), user=SimpleNamespace(id=int(ctx['user_id'])),
            guild=None, _state=client._connection, type=discord.InteractionType.autocomplete,
            response=SimpleNamespace(is_done=lambda: bool(received), autocomplete=AsyncMock(side_effect=send)),
            data=dict(name='매수검토', guild_id=ctx['guild_id'], options=[
                dict(name='종목코드', type=3, value=code), dict(name='수량', type=4, value=1),
                dict(name='지정가', type=3, focused=True, value='')]))
        await client.tree._call(msg)
        assert received[0].value == expected, msg.namespace.__dict__


@pytest.mark.asyncio
@pytest.mark.parametrize('command_name', ['매수검토'])
async def test_selecting_explanatory_option_never_enters_order_workflow(tmp_path, command_name):
    config, ctx, _, _ = setup(tmp_path)
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        client.us_manual_orders.handle = AsyncMock()
        msg = interaction(ctx)
        await client.respond(msg, command_name, code='ETON',quantity=1,limit='참고가격없음')
        client.us_manual_orders.handle.assert_not_awaited()
        assert '안내 문구' in msg.response.send_message.call_args.args[0]
        assert msg.response.send_message.call_args.kwargs['ephemeral'] is True
