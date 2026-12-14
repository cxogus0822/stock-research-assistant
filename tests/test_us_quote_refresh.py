from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app.us_manual_orders import read_fresh_quotes, preview
from tests.test_us_manual_orders import NOW, snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize('stale_part', ['prices','orderbook'])
async def test_stale_prices_or_book_are_automatically_requeried_once(stale_part):
    snap = snapshot()
    calls = []
    async def get(path, params=None, **kwargs):
        calls.append(path)
        count = calls.count(path)
        if path == 'buying-power':
            return snap['cash']
        if path == 'prices':
            return [{**snap['prices'][0], 'timestamp':(NOW-timedelta(minutes=10)).isoformat()
                     if count == 1 and stale_part == path else NOW.isoformat()}]
        if path == 'orderbook':
            return {**snap['book'], 'timestamp':(NOW-timedelta(minutes=12)).isoformat()
                    if count == 1 and stale_part == path else NOW.isoformat()}
        raise AssertionError(path)
    result = await read_fresh_quotes(SimpleNamespace(get=get),'NVDA',clock=lambda:NOW)
    assert result['quote_reads'] == 2
    assert calls == ['buying-power','prices','orderbook'] * 2
    assert not preview({**snap, **result},'NVDA',2,'120.55',now=NOW)['blockers']


@pytest.mark.asyncio
async def test_persistent_old_values_remain_blocked_with_provider_time_after_bounded_refresh():
    snap = snapshot()
    old = (NOW-timedelta(minutes=10)).isoformat()
    snap['prices'][0]['timestamp'] = old
    snap['book']['timestamp'] = old
    client = SimpleNamespace(get=AsyncMock(side_effect=lambda path, *args, **kwargs:
        {'buying-power':snap['cash'],'prices':snap['prices'],'orderbook':snap['book']}[path]))
    result = await read_fresh_quotes(client,'NVDA',clock=lambda:NOW)
    assert client.get.await_count == 6
    assert result['prices'][0]['timestamp'] == old and result['book']['timestamp'] == old
    blockers = preview({**snap, **result},'NVDA',2,'120.55',now=NOW)['blockers']
    assert len(blockers) == 2
    assert all('자동 재조회 후에도' in b and '마지막 제공 09/30 00:50:00 KST' in b for b in blockers)


@pytest.mark.asyncio
async def test_fresh_quotes_do_not_trigger_extra_reads():
    snap = snapshot()
    client = SimpleNamespace(get=AsyncMock(side_effect=lambda path, *args, **kwargs:
        {'buying-power':snap['cash'],'prices':snap['prices'],'orderbook':snap['book']}[path]))
    result = await read_fresh_quotes(client,'NVDA',clock=lambda:NOW)
    assert result['quote_reads'] == 1 and client.get.await_count == 3
