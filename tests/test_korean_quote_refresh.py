from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app.order_quotes import read_fresh_quotes
from backend.app.korean_order_preview import preview, snapshot_from_client
from tests.order_fixtures import NOW, snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize('stale_part',['prices','orderbook'])
@pytest.mark.parametrize('recovers',[True,False])
async def test_korean_snapshot_automatically_requeries_krw_quotes_and_preserves_real_timestamps(monkeypatch,stale_part,recovers):
    data = snapshot()
    calls = []
    old = (NOW-timedelta(minutes=5)).isoformat()
    async def get(path, params=None, **kwargs):
        calls.append(path)
        values = {'stocks':[data['stock']],'market-calendar/KR':data['calendar'],
                  'stocks/005930/warnings':[], 'commissions':data['commissions'],'price-limits':data['limits'],
                  'buying-power':data['cash'],'prices':data['prices'],'orderbook':data['book']}
        if path == 'buying-power':
            assert params == {'currency':'KRW'} and kwargs['account'] is True
        if path in ('prices','orderbook'):
            value = dict(data['prices'][0] if path == 'prices' else data['book'])
            if path == stale_part and (not recovers or calls.count(path)==1):
                value['timestamp'] = old
            return [value] if path == 'prices' else value
        return values[path]
    async def refresh(client, code, *, currency):
        return await read_fresh_quotes(client,code,currency=currency,clock=lambda:NOW)
    monkeypatch.setattr('backend.app.korean_order_preview.read_fresh_quotes',refresh)
    result = await snapshot_from_client(SimpleNamespace(get=get),'005930')
    assert result['quote_reads'] == 2
    assert calls.count('prices') == calls.count('orderbook') == calls.count('buying-power') == 2
    assert 'candles' not in calls and all('orders' not in path for path in calls)
    checked = preview(result,'005930',2,'10000',now=NOW)
    if recovers:
        assert not checked['blockers']
    else:
        assert len(checked['blockers']) == 1
        assert '자동 재조회 후에도' in checked['blockers'][0] and '09/29 09:55:00' in checked['blockers'][0]
        assert checked['quote_at' if stale_part == 'prices' else 'book_at'] == old
