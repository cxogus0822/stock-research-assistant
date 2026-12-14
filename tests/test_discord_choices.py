from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app.discord_choices import Choices
from backend.app.discord_commands import write_private_json
from scripts.discord_bot import BriefingClient
from tests.test_discord_commands import interaction
from tests.test_us_manual_orders import NOW, setup, review


def files(tmp_path):
    directory = tmp_path/'discord'
    ctx, broker, service = setup(directory)
    config = {**service.config, 'channel_id':'1554000000000000002'}
    write_private_json(directory/'connection.json', config)
    write_private_json(tmp_path/'briefings/us/universe.json', {
        'NVDA':dict(symbol='NVDA', name='엔비디아', englishName='NVIDIA'),
        'AAPL':dict(symbol='AAPL', name='애플'),
        'GOOG':dict(symbol='GOOG', name='알파벳 클래스 C'),
        'GOOGL':dict(symbol='GOOGL', name='알파벳 클래스 A'),
        **{f'ZZ{i}':dict(symbol=f'ZZ{i}', name=f'회사 {i}') for i in range(40)}})
    write_private_json(tmp_path/'briefings/korean-universe/20260929.json', {
        'stocks':[dict(code='005930', name='삼성전자'), dict(code='000660', name='SK하이닉스')]})
    write_private_json(directory/'us-briefing.json', dict(date='2026-09-29', generated_at=(NOW-timedelta(hours=2)).isoformat(),
        stocks=[dict(symbol='NVDA', name='엔비디아')]))
    return config, ctx, broker, service, Choices(config, directory)


def test_name_ticker_today_blank_and_multiple_classes(tmp_path):
    _, ctx, _, _, choices = files(tmp_path)
    assert choices.stocks(ctx, '엔비', now=NOW) == [('오늘 브리핑 · 엔비디아 · NVDA', 'NVDA')]
    assert choices.stocks(ctx, 'nvid', now=NOW)[0][1] == 'NVDA'
    assert choices.stocks(ctx, 'nv', now=NOW)[0][1] == 'NVDA'
    assert choices.stocks(ctx, '', now=NOW)[0][1] == 'NVDA'
    assert len(choices.stocks(ctx, '', now=NOW)) == 25
    assert {v for _,v in choices.stocks(ctx, '알파벳', now=NOW)} == {'GOOG', 'GOOGL'}
    assert not choices.stocks(ctx, '없는회사', now=NOW)
    assert not choices.stocks(ctx, '', now=NOW, domestic_only=True)


def test_stale_report_not_promoted_and_cache_refreshes(tmp_path):
    _, ctx, _, _, choices = files(tmp_path)
    assert not choices.stocks(ctx, '엔비', now=NOW+timedelta(days=1))[0][0].startswith('오늘')
    choices.stocks(ctx, '엔비', now=NOW)
    write_private_json(tmp_path/'briefings/us/universe.json', {'NVDA':dict(symbol='NVDA', name='새로운이름')})
    assert choices.stocks(ctx, '새로운', now=NOW)[0][1] == 'NVDA'


def test_authorization_and_market_isolation(tmp_path):
    config, ctx, _, _, choices = files(tmp_path)
    for field in ('user_id','guild_id','channel_id','application_id'):
        assert not choices.stocks({**ctx, field:'1554000000000000099'}, '', now=NOW)
    domestic = {**ctx, 'channel_id':config['channel_id']}
    assert choices.stocks(domestic, '삼성', now=NOW)[0][1] == '005930'
    assert not choices.stocks(domestic, '엔비', now=NOW)
    assert not choices.stocks(ctx, '삼성', now=NOW)


@pytest.mark.asyncio
async def test_order_choices_are_owner_only_unexpired_and_separate(tmp_path):
    config, ctx, broker, service, choices = files(tmp_path)
    # No report needed for this manual price review.
    (tmp_path/'discord/us-briefing.json').unlink()
    rid = await review(service, ctx, tmp_path/'discord')
    rows = choices.orders(ctx, '엔비', command='실주문확인', now=NOW)
    assert len(rows) == 1 and rows[0][1] == rid and '2주 × $120.55' in rows[0][0]
    assert not choices.orders(ctx, '', command='실주문확인', now=NOW+timedelta(seconds=121))
    assert choices.orders(ctx, '', command='주문조회', now=NOW+timedelta(seconds=121))[0][1] == rid
    assert not choices.orders({**ctx, 'user_id':'1554000000000000099'}, '', command='주문조회', now=NOW)
    assert not choices.orders({**ctx, 'channel_id':config['channel_id']}, '', command='주문조회', now=NOW)
    broker.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_discord_autocomplete_schema_authorized_local_and_us_order_routing(tmp_path):
    config, ctx, broker, service, choices = files(tmp_path)
    (tmp_path/'discord/us-briefing.json').unlink()
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        client.us_manual_orders = service
        command = client.tree.get_command('매수검토', guild=client.target_guild)
        schema = command.to_dict(client.tree)
        opts = {o['name']:o for o in schema['options']}
        assert opts['종목코드']['autocomplete'] is True
        assert opts['지정가']['type'] == 3  # STRING preserves decimal USD prices.
        confirm = client.tree.get_command('실주문확인', guild=client.target_guild).to_dict(client.tree)
        assert confirm['options'][0]['autocomplete'] is True
        msg = interaction(ctx)
        msg.response.defer = AsyncMock()
        msg.edit_original_response = AsyncMock()
        msg.command = command
        result = await client.autocomplete(msg, '엔비', kind='stocks')
        assert result[0].value == 'NVDA'
        await client.respond(msg, '매수검토', code='NVDA', quantity=2, limit='120.55')
        assert '$120.55' in msg.edit_original_response.call_args.kwargs['content']
        assert msg.response.defer.call_args.kwargs['ephemeral'] is True
        broker.submit.assert_not_awaited()
        changed = {**config, 'us_schedule_enabled':True}
        write_private_json(tmp_path/'discord/connection.json', changed)
        assert await client.autocomplete(msg, '엔비', kind='stocks') == []
