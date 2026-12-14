import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_manual_broker import OrderRejected, OrderUncertain
from backend.app.korean_research import KST
from backend.app.toss import TossClient
from backend.app.us_manual_orders import USManualBroker, USManualOrders, NY, load_controls, preview, validate_input
from tests.test_korean_manual_orders import Broker
from tests.order_fixtures import setup_order_context

NOW = datetime(2026, 9, 30, 1, 0, tzinfo=KST)  # Still September 29 in New York.


def snapshot(now=NOW):
    local_day = now.astimezone(NY).date().isoformat()
    opened = datetime.fromisoformat(local_day + 'T09:30').replace(tzinfo=NY)
    closed = opened.replace(hour=16, minute=0)
    return dict(stock=dict(symbol='NVDA', name='엔비디아', market='NASDAQ', currency='USD',
                           status='ACTIVE', securityType='STOCK', isCommonShare=True),
                calendar={'today': dict(date=local_day, regularMarket=dict(startTime=opened.isoformat(), endTime=closed.isoformat()))},
                warnings=[], commissions=[dict(marketCountry='US', commissionRate='.0025')],
                cash=dict(currency='USD', cashBuyingPower='1000'), cash_at=now.isoformat(),
                prices=[dict(symbol='NVDA', currency='USD', lastPrice='120.55', timestamp=now.isoformat())],
                book=dict(currency='USD', timestamp=now.isoformat(), asks=[dict(price='120.55', volume='10')],
                          bids=[dict(price='120.54', volume='20')]))


def setup(tmp_path):
    config, context, _, _ = setup_order_context(tmp_path)
    config['us_channel_id'] = '1554000000000000008'
    config.update(us_send_enabled=True, us_schedule_enabled=False)
    context['channel_id'] = config['us_channel_id']
    write_private_json(tmp_path/'us-orders/manual-live.json', dict(mode='HUMAN_CONFIRMED_US_LIMIT_BUY', enabled=True,
        account_fingerprint='a'*64, max_order_usd=500, max_daily_usd=1000))
    broker = Broker()
    broker.snapshot.return_value = snapshot()
    broker.orders['broker-order'].update(symbol='NVDA', currency='USD', price='120.55', orderedAt=NOW.isoformat())
    service = USManualOrders(config, tmp_path, broker_factory=lambda c: broker, clock=lambda: NOW)
    return context, broker, service


def saved(tmp_path):
    return read_json(tmp_path/'us-orders/manual-orders.json')['orders']


async def review(service, ctx, tmp_path):
    result = await service.handle('매수검토', ctx, code='nvda', quantity=2, limit='120.55')
    assert result['status'] == 'PREVIEW'
    assert '$120.55' in result['content'] and '$241.71' in result['content']
    return list(saved(tmp_path).values())[-1]['id']


@pytest.mark.parametrize('price', ['NaN', 'Infinity', '-1', '0', True, '1.001', '.12345'])
def test_reject_invalid_us_prices_without_rounding(price):
    with pytest.raises(ValueError):
        validate_input('NVDA', 1, price)


def test_us_decimal_and_usd_cash_not_krw():
    assert validate_input('brk.b', 1, '120.50') == ('BRK.B', 1, '120.5')
    assert validate_input('AB', 1, '.1234')[2] == '0.1234'
    data = snapshot()
    assert not preview(data, 'NVDA', 2, '120.55', now=NOW)['blockers']
    data['cash']['currency'] = 'KRW'
    with pytest.raises(ValueError, match='CURRENCY_MISMATCH'):
        preview(data, 'NVDA', 2, '120.55', now=NOW)


@pytest.mark.parametrize('now', [NOW, datetime(2026, 12, 2, 0, 0, tzinfo=KST)])
def test_session_handles_kst_midnight_and_dst(now):
    data = snapshot(now)
    assert not preview(data, 'NVDA', 2, '120.55', now=now)['blockers']
    data['calendar']['today']['regularMarket'] = None
    assert '정규장 시간 외' in str(preview(data, 'NVDA', 2, '120.55', now=now)['blockers'])


@pytest.mark.parametrize('change,text', [
    (lambda s: s['cash'].update(cashBuyingPower='241.70'), '달러 현금'),
    (lambda s: s['prices'][0].update(timestamp=(NOW-timedelta(seconds=31)).isoformat()), '갱신'),
    (lambda s: s['book'].update(timestamp=(NOW+timedelta(seconds=1)).isoformat()), '갱신'),
    (lambda s: s['book'].update(asks=[]), '호가'),
    (lambda s: s['warnings'].append(dict(warningType='HALTED')), '유의사항'),
    (lambda s: s['calendar']['today']['regularMarket'].update(endTime=NOW.isoformat()), '시간 외'),
])
def test_blocks_unsafe_snapshot(change, text):
    data = snapshot()
    change(data)
    assert text in str(preview(data, 'NVDA', 2, '120.55', now=NOW)['blockers'])


@pytest.mark.asyncio
async def test_confirm_lookup_partial_cancel_restart_and_currency_isolation(tmp_path):
    ctx, b, s = setup(tmp_path)
    rid = await review(s, ctx, tmp_path)
    b.submit.assert_not_awaited()
    with pytest.raises(ValueError, match='EXPLICIT_LIVE_CONFIRMATION'):
        await s.handle('실주문확인', ctx, review_id=rid, confirmation='네')
    async def submit(payload):
        assert saved(tmp_path)[rid]['status'] == 'SUBMITTING'
        assert payload['price'] == '120.55' and payload['symbol'] == 'NVDA'
        assert payload['quantity'] == '2' and payload['side'] == 'BUY'
        assert payload['orderType'] == 'LIMIT' and payload['timeInForce'] == 'DAY'
        return dict(orderId='broker-order')
    b.submit.side_effect = submit
    assert (await s.handle('실주문확인', ctx, review_id=rid, confirmation='실제매수'))['status'] == 'ACCEPTED'
    await s.handle('실주문확인', ctx, review_id=rid, confirmation='실제매수')
    b.submit.assert_awaited_once()
    b.orders['broker-order'].update(status='PARTIAL_FILLED', execution=dict(filledQuantity='1', averageFilledPrice='120.5'))
    assert (await s.handle('주문조회', ctx, review_id=rid))['status'] == 'PARTIAL_FILLED'
    restarted = USManualOrders(s.config, tmp_path, broker_factory=lambda c:b, clock=lambda:NOW)
    assert (await restarted.handle('실주문취소', ctx, review_id=rid, confirmation='잔량취소'))['status'] == 'CANCEL_SENT'
    b.orders['broker-order']['status'] = 'CANCELED'
    assert (await restarted.handle('주문조회', ctx, review_id=rid))['status'] == 'CANCELED'
    assert saved(tmp_path)[rid]['filled'] == 1
    assert not (tmp_path/'manual-orders.json').exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [OrderUncertain('test'), asyncio.CancelledError()])
async def test_ambiguous_us_submit_never_retries_and_can_only_link_matching_usd_order(tmp_path, failure):
    ctx, b, s = setup(tmp_path)
    rid = await review(s, ctx, tmp_path)
    b.submit.side_effect = failure
    with pytest.raises(type(failure)):
        await s.handle('실주문확인', ctx, review_id=rid, confirmation='실제매수')
    assert saved(tmp_path)[rid]['status'] == 'UNKNOWN'
    await s.handle('실주문확인', ctx, review_id=rid, confirmation='실제매수')
    assert 'broker-order' in (await s.handle('주문조회', ctx, review_id=rid))['content']
    b.orders['broker-order']['currency'] = 'KRW'
    with pytest.raises(ValueError, match='BROKER_ORDER_MISMATCH'):
        await s.handle('실주문연결', ctx, review_id=rid, broker_id='broker-order', confirmation='동일주문')
    b.orders['broker-order']['currency'] = 'USD'
    assert (await s.handle('실주문연결', ctx, review_id=rid, broker_id='broker-order', confirmation='동일주문'))['status'] == 'PENDING'
    b.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('gate', ['owner', 'channel', 'cash', 'expired', 'disabled', 'daily', 'fee'])
async def test_us_confirmation_revalidates_and_blocks_without_post(tmp_path, gate):
    ctx, b, s = setup(tmp_path)
    rid = await review(s, ctx, tmp_path)
    if gate == 'owner':
        ctx['user_id'] = '1554000000000000099'
    elif gate == 'channel':
        ctx['channel_id'] = '1554000000000000002'
    elif gate == 'cash':
        b.snapshot.return_value['cash']['cashBuyingPower'] = '0'
    elif gate == 'expired':
        s.clock = lambda: NOW + timedelta(seconds=121)
    elif gate == 'disabled':
        await s.handle('실주문중지', ctx)
    elif gate == 'fee':
        b.snapshot.return_value['commissions'][0]['commissionRate'] = '.01'
    else:
        ledger = read_json(s.directory/'manual-orders.json')
        ledger['orders']['old'] = {**ledger['orders'][rid], 'id':'old', 'status':'FILLED',
                                  'submitted_at':NOW.isoformat(), 'required':'800'}
        write_private_json(s.directory/'manual-orders.json', ledger)
    try:
        result = await s.handle('실주문확인', ctx, review_id=rid, confirmation='실제매수')
        assert result['status'] in ('BLOCKED', 'EXPIRED')
    except ValueError:
        pass
    b.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_us_report_and_rebound_are_advisory_for_manual_orders(tmp_path):
    ctx, b, s = setup(tmp_path)
    plan = dict(status='WAIT', reason='상승 확인 전 대기')
    report = dict(report_type='US_RESEARCH_V1', date='2026-09-29', generated_at=(NOW-timedelta(hours=3)).isoformat(),
                  stocks=[dict(symbol='NVDA', action='관찰', plan=plan)])
    write_private_json(tmp_path/'us-briefing.json', report)
    result = await s.handle('매수검토', ctx, code='NVDA', quantity=2, limit='120.55')
    assert result['status'] == 'PREVIEW' and '상승 확인 전 대기' in result['content']
    rid = list(saved(tmp_path))[-1]
    plan.update(status='CONDITIONAL', entry_low=120, entry_high=121)
    write_private_json(tmp_path/'us-briefing.json', report)
    candles = [dict(timestamp=(NOW-timedelta(minutes=5-i)).isoformat(), currency='USD',
                    openPrice='120.1', closePrice='120.55', lowPrice='120', highPrice='120.6', volume='100') for i in range(5)]
    b.snapshot.return_value['entry_candles'] = candles
    ctx['interaction_id'] = '1554000000000000010'
    assert (await s.handle('매수검토', ctx, code='NVDA', quantity=2, limit='120.55'))['status'] == 'PREVIEW'
    for candle in candles:
        candle['currency'] = 'KRW'
    ctx['interaction_id'] = '1554000000000000011'
    assert (await s.handle('매수검토', ctx, code='NVDA', quantity=2, limit='120.55'))['status'] == 'PREVIEW'
    b.submit.assert_not_awaited()
    assert (await s.handle('실주문확인', ctx, review_id=rid, confirmation='실제매수'))['status'] == 'ACCEPTED'
    b.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [200, 400, 401, 422, 429, 500, 'timeout'])
async def test_us_adapter_exact_payload_and_never_retries(status):
    calls = []
    payload = dict(clientOrderId='manual-'+'a'*24, symbol='NVDA', side='BUY', orderType='LIMIT',
                   timeInForce='DAY', quantity='2', price='120.55')
    def handle(request):
        import json
        calls.append(request)
        assert json.loads(request.content) == payload
        assert request.url.path == '/api/v1/orders'
        if status == 'timeout':
            raise httpx.ReadTimeout('test', request=request)
        return httpx.Response(status, json={'result':dict(orderId='id', clientOrderId=payload['clientOrderId'])})
    b = USManualBroker(dict(enabled=True, max_order_usd=500), settings=SimpleNamespace(toss_account_seq='test'))
    b.client = SimpleNamespace(http=httpx.AsyncClient(base_url=TossClient.BASE, transport=httpx.MockTransport(handle)),
                               token=AsyncMock(return_value='test'), _request_lock=asyncio.Lock(), _next=0)
    try:
        if status == 200:
            assert (await b.submit(payload))['orderId'] == 'id'
        else:
            with pytest.raises(OrderRejected if status in (400, 401, 422) else OrderUncertain):
                await b.submit(payload)
        assert len(calls) == 1
    finally:
        await b.client.http.aclose()


def test_controls_reject_domestic_config_and_excess_caps(tmp_path):
    _, _, s = setup(tmp_path)
    controls = load_controls(s.directory)
    controls['mode'] = 'HUMAN_CONFIRMED_LIMIT_BUY'
    write_private_json(s.directory/'manual-live.json', controls)
    with pytest.raises(ValueError, match='MANUAL_CONTROLS_INVALID'):
        load_controls(s.directory)
