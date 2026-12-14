from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.app.korean_order_preview import preview, read_snapshot, validate_input
from backend.app.korean_research import KST
from tests.order_fixtures import NOW, snapshot


@pytest.mark.parametrize('limit', ['NaN', 'Infinity', '-1', '0', True, '10000.5', '10001', '1e100'])
def test_invalid_limit_never_reaches_broker(limit):
    with pytest.raises(ValueError):
        validate_input('005930', 1, limit)


@pytest.mark.parametrize('change,expected', [
    (lambda s: s['cash'].update(cashBuyingPower='0'), '현금'),
    (lambda s: s['prices'][0].update(timestamp=(NOW - timedelta(seconds=31)).isoformat()), '갱신'),
    (lambda s: s['book'].update(timestamp=(NOW + timedelta(seconds=1)).isoformat()), '갱신'),
    (lambda s: s['calendar']['today'].update(integrated=None), '시간 외'),
    (lambda s: s['stock']['koreanMarketDetail'].update(krxTradingSuspended=True), '거래정지'),
    (lambda s: s['warnings'].append({'warningType': 'UNKNOWN_NEW_WARNING'}), '유의사항'),
    (lambda s: s['book'].update(asks=[]), '호가'),
])
def test_preview_explains_blockers_without_ordering(change, expected):
    data = snapshot()
    change(data)
    result = preview(data, '005930', 2, 10000, now=NOW)
    assert expected in ' '.join(result['blockers'])
    assert result['executable'] is False


@pytest.mark.asyncio
async def test_provider_uses_get_only_and_checks_symbol(monkeypatch):
    data = snapshot()
    data['prices'][0]['timestamp'] = datetime.now(KST).isoformat()
    data['book']['timestamp'] = datetime.now(KST).isoformat()
    calls = []
    class FakeClient:
        def __init__(self, settings): pass
        async def get(self, path, params=None, account=False):
            calls.append(path)
            values = {'stocks': [data['stock']], 'market-calendar/KR': data['calendar'],
                      'stocks/005930/warnings': [], 'commissions': data['commissions'],
                      'price-limits': data['limits'], 'buying-power': data['cash'],
                      'prices': data['prices'], 'orderbook': data['book'], 'candles': {'candles': []}}
            return values[path]
        async def close(self): pass
    monkeypatch.setattr('backend.app.korean_order_preview.Settings', lambda: SimpleNamespace(dry_run=True, data_source='toss'))
    monkeypatch.setattr('backend.app.broker_runtime.socket', SimpleNamespace(
        socket=lambda: SimpleNamespace(bind=lambda address: None, close=lambda: None)))
    result = await read_snapshot('005930', client_factory=FakeClient)
    assert result['source'] == 'TOSS_READ_ONLY'
    assert len(calls) == 8 and not any('orders' in path for path in calls)
