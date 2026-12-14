from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from backend.app.discord_commands import read_json
from scripts.discord_bot import BriefingClient
from tests.test_discord_choices import files


@pytest.mark.asyncio
async def test_full_tree_dispatch_records_real_response_ack_and_no_private_payload(tmp_path):
    config, ctx, _, _, _ = files(tmp_path)
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        sent = []
        async def send(choices):
            sent.extend(choices)
        response = SimpleNamespace(is_done=lambda: bool(sent), autocomplete=AsyncMock(side_effect=send))
        msg = SimpleNamespace(application_id=int(ctx['application_id']), guild_id=int(ctx['guild_id']),
                              channel_id=int(ctx['channel_id']), user=SimpleNamespace(id=int(ctx['user_id'])),
                              guild=None, _state=client._connection, type=discord.InteractionType.autocomplete,
                              response=response, data=dict(name='매수검토', guild_id=ctx['guild_id'],
                              options=[dict(name='종목코드',type=3,focused=True,value='엔비')]))
        await client.tree._call(msg)
        assert sent[0].value == 'NVDA'
        events = read_json(tmp_path/'discord/autocomplete-runtime.json')['events']
        assert [e['stage'] for e in events] == ['RECEIVED','CHOICES_READY','RESPONSE_CHECK']
        assert events[-1]['acknowledged'] is True
        assert events[1]['count'] == 1 and events[1]['market'] == 'US'
        raw = (tmp_path/'discord/autocomplete-runtime.json').read_text()
        assert ctx['user_id'] not in raw and '엔비' not in raw and 'token' not in raw


@pytest.mark.asyncio
async def test_trace_distinguishes_wrong_channel_without_recording_user_id(tmp_path):
    config, ctx, _, _, _ = files(tmp_path)
    async with BriefingClient(config, directory=tmp_path/'discord') as client:
        msg = SimpleNamespace(application_id=int(ctx['application_id']), guild_id=int(ctx['guild_id']),
                              channel_id=123, user=SimpleNamespace(id=int(ctx['user_id'])), data={})
        assert await client.autocomplete(msg,'엔비',kind='stocks') == []
        event = read_json(tmp_path/'discord/autocomplete-runtime.json')['events'][-1]
        assert event['owner_match'] and event['guild_match'] and event['market'] is None
