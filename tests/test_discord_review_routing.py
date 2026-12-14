from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from backend.app.discord_commands import write_private_json
from scripts.discord_bot import BriefingClient
from tests.test_discord_choices import files
from tests.test_discord_commands import interaction


@pytest.mark.asyncio
@pytest.mark.parametrize('command_name', ['브리핑', '매수검토'])
@pytest.mark.parametrize('market', ['US', 'KR'])
async def test_registered_autocomplete_callback_uses_interaction_market(tmp_path, command_name, market):
    config, ctx, _, _, _ = files(tmp_path)
    write_private_json(tmp_path/'briefings/us/universe.json', {'ETON':dict(symbol='ETON', name='이턴 파마슈티컬스')})
    if market == 'KR':
        ctx['channel_id'] = config['channel_id']
    query, symbol = ('이턴', 'ETON') if market == 'US' else ('삼성', '005930')
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        cmd = client.tree.get_command(command_name, guild=client.target_guild)
        msg = interaction(ctx)
        msg.command = cmd
        msg.response.is_done = lambda: False
        msg.response.autocomplete = AsyncMock()
        # Exercise discord.py's actual dispatch, including renamed Korean option names.
        await cmd._invoke_autocomplete(msg, '종목코드', SimpleNamespace(**{'종목코드':query}))
        result = msg.response.autocomplete.call_args.args[0]
        assert any(c.value == symbol for c in result)
        assert all(c.value != ('005930' if market == 'US' else 'ETON') for c in result)



@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['KR', 'US'])
async def test_review_routes_to_live_service_with_reservation_options(tmp_path, market):
    config, ctx, _, _, _ = files(tmp_path)
    if market == 'KR':
        ctx['channel_id'] = config['channel_id']
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        for service in (client.manual_orders, client.us_manual_orders):
            service.handle = AsyncMock(return_value={'content': '실제 주문 검토', 'status':'PREVIEW'})
        command = client.tree.get_command('매수검토', guild=client.target_guild)
        opts = {o['name']:o for o in command.to_dict(client.tree)['options']}
        assert opts['지정가']['required'] and opts['지정가']['autocomplete']
        assert opts['종목코드']['autocomplete']
        assert opts['장시작예약']['type'] == 5 and not opts['장시작예약']['required']
        msg = interaction(ctx)
        msg.response.defer = AsyncMock()
        msg.edit_original_response = AsyncMock()
        await command.callback(msg, 'ETON' if market == 'US' else '005930', 1, '100', True)
        chosen = client.us_manual_orders if market == 'US' else client.manual_orders
        other = client.manual_orders if market == 'US' else client.us_manual_orders
        assert chosen.handle.await_args.args[0] == '매수검토'
        assert chosen.handle.await_args.kwargs == dict(code='ETON' if market == 'US' else '005930', quantity=1, limit='100', reserve=True)
        other.handle.assert_not_awaited()
        msg2 = interaction({**ctx, 'interaction_id':'1554000000000000098'})
        msg2.response.defer = AsyncMock()
        msg2.edit_original_response = AsyncMock()
        await command.callback(msg2, 'ETON' if market == 'US' else '005930', 1, '100')
        assert chosen.handle.await_args.kwargs['reserve'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('old_name', ['실주문조회', '실매수검토', '모의주문확인', '모의주문조회', '모의주문취소'])
async def test_retired_commands_never_reach_order_services(tmp_path, old_name):
    config, ctx, _, _, _ = files(tmp_path)
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        client.manual_orders.handle = AsyncMock()
        client.us_manual_orders.handle = AsyncMock()
        msg = interaction(ctx)
        await client.respond(msg, old_name)
        assert '삭제' in msg.response.send_message.call_args.args[0]
        assert client.tree.get_command(old_name, guild=client.target_guild) is None
        client.manual_orders.handle.assert_not_awaited()
        client.us_manual_orders.handle.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('unrelated', [False, True])
async def test_registration_retires_only_known_old_commands(tmp_path, unrelated):
    import discord
    from unittest.mock import MagicMock
    from scripts.discord_bot import RETIRED_COMMANDS
    config, _, _, _, _ = files(tmp_path)
    async with BriefingClient(config, directory=tmp_path/'discord', sync_commands=True) as client:
        client._connection.user = SimpleNamespace(id=int(config['bot_id']))
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild.id = int(config['guild_id'])
        client.fetch_channel = AsyncMock(return_value=channel)
        names = {c.name for c in client.tree.get_commands(guild=client.target_guild)}
        def remote(name):
            return SimpleNamespace(name=name, id=1, type=discord.AppCommandType.chat_input, to_dict=lambda: {})
        old = [remote(n) for n in names | RETIRED_COMMANDS]
        if unrelated:
            old.append(remote('별도명령'))
        client.tree.fetch_commands = AsyncMock(side_effect=[old, [remote(n) for n in names]])
        client.tree.sync = AsyncMock()
        if unrelated:
            with pytest.raises(ValueError, match='UNRELATED_COMMANDS_EXIST'):
                await client.setup_hook()
            client.tree.sync.assert_not_awaited()
        else:
            await client.setup_hook()
            client.tree.sync.assert_awaited_once_with(guild=client.target_guild)
            import json
            saved = json.loads((tmp_path/'discord/registered-commands.json').read_text())
            assert {c['name'] for c in saved['commands']} == names
            assert len(names) == 8 and not names & RETIRED_COMMANDS
