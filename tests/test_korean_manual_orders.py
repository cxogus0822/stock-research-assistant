import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_manual_broker import ManualBroker, OrderRejected, OrderUncertain
from backend.app.korean_manual_orders import ManualOrders
from backend.app.toss import TossClient
from tests.order_fixtures import NOW, setup_order_context, snapshot


class Broker:
    def __init__(self):
        self.snapshot=AsyncMock(return_value=snapshot())
        self.submit=AsyncMock(return_value={'orderId':'broker-order','clientOrderId':'checked-in-adapter'})
        self.cancel=AsyncMock(return_value={'orderId':'cancel-order'})
        self.lookup=AsyncMock(side_effect=lambda key:self.orders[key])
        self.candidates=AsyncMock(side_effect=lambda row:list(self.orders.values()))
        self.orders={'broker-order':self.order()}

    def order(self, **extra):
        return {'orderId':'broker-order','symbol':'005930','side':'BUY','orderType':'LIMIT','timeInForce':'DAY',
                'currency':'KRW','price':'10000','quantity':'2','orderedAt':NOW.isoformat(),'status':'PENDING',
                'execution':{'filledQuantity':'0','averageFilledPrice':None},**extra}

    async def __aenter__(self):
        return self

    async def __aexit__(self,*exc):
        pass


def setup(tmp_path):
    config,ctx,_,_=setup_order_context(tmp_path)
    write_private_json(tmp_path/'manual-live.json',{'mode':'HUMAN_CONFIRMED_LIMIT_BUY','enabled':True,
        'account_fingerprint':'a'*64,'max_order_krw':1_000_000,'max_daily_krw':2_000_000})
    broker=Broker()
    service=ManualOrders(config,tmp_path,broker_factory=lambda controls:broker,clock=lambda:NOW)
    return ctx,broker,service


def saved(tmp_path):
    return read_json(tmp_path/'manual-orders.json')['orders']


async def review(service,ctx,tmp_path):
    result=await service.handle('매수검토',ctx,code='005930',quantity=2,limit=10000)
    assert result['status']=='PREVIEW'
    return list(saved(tmp_path).values())[-1]['id']


@pytest.mark.asyncio
async def test_explicit_confirmation_durable_intent_partial_fill_cancel_and_restart(tmp_path):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    b.submit.assert_not_awaited()
    with pytest.raises(ValueError,match='EXPLICIT_LIVE_CONFIRMATION'):
        await s.handle('실주문확인',ctx,review_id=rid,confirmation='네')
    async def submit(payload):
        r=saved(tmp_path)[rid]
        assert r['status']=='SUBMITTING' and r['client_id']==payload['clientOrderId']
        assert payload=={'clientOrderId':r['client_id'],'symbol':'005930','side':'BUY','orderType':'LIMIT',
                         'timeInForce':'DAY','quantity':'2','price':'10000'}
        return {'orderId':'broker-order'}
    b.submit.side_effect=submit
    result=await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    assert result['status']=='ACCEPTED' and saved(tmp_path)[rid]['filled']==0
    await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    b.submit.assert_awaited_once()
    b.orders['broker-order'].update(status='PARTIAL_FILLED',execution={'filledQuantity':'1','averageFilledPrice':'9990'})
    result=await s.handle('주문조회',ctx,review_id=rid)
    assert result['status']=='PARTIAL_FILLED' and saved(tmp_path)[rid]['filled']==1
    s=ManualOrders(s.config,tmp_path,broker_factory=lambda c:b,clock=lambda:NOW)
    result=await s.handle('실주문취소',ctx,review_id=rid,confirmation='잔량취소')
    assert result['status']=='CANCEL_SENT' and saved(tmp_path)[rid]['cancel_id']=='cancel-order'
    b.orders['cancel-order']={'orderId':'cancel-order','status':'PENDING_CANCEL'}
    await s.handle('실주문취소',ctx,review_id=rid,confirmation='잔량취소')
    b.cancel.assert_awaited_once()
    b.orders['broker-order']['status']='CANCELED'
    assert (await s.handle('주문조회',ctx,review_id=rid))['status']=='CANCELED'
    assert saved(tmp_path)[rid]['filled']==1


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',[OrderUncertain('test'),asyncio.CancelledError()])
async def test_timeout_or_task_cancellation_stays_unknown_never_retries_even_after_restart(tmp_path,failure):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    b.submit.side_effect=failure
    with pytest.raises(type(failure)):
        await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    assert saved(tmp_path)[rid]['status']=='UNKNOWN'
    s=ManualOrders(s.config,tmp_path,broker_factory=lambda c:b,clock=lambda:NOW+timedelta(minutes=11))
    assert (await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수'))['status']=='UNKNOWN'
    b.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_retry_on_post_4xx_and_no_fake_fill(tmp_path):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    b.submit.side_effect=OrderRejected('test')
    result=await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    assert result['status']=='REJECTED' and saved(tmp_path)[rid]['filled']==0
    await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    b.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_unresolved_submission_blocks_other_previews_until_owner_links_verified_order(tmp_path):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    b.submit.side_effect=OrderUncertain('test')
    with pytest.raises(OrderUncertain):
        await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    other_ctx={**ctx,'interaction_id':'1554000000000000005'}
    other=await review(s,other_ctx,tmp_path)
    with pytest.raises(ValueError,match='UNRESOLVED_LIVE_ORDER'):
        await s.handle('실주문확인',other_ctx,review_id=other,confirmation='실제매수')
    text=(await s.handle('주문조회',ctx,review_id=rid))['content']
    assert 'broker-order' in text and '자동으로 같은 주문' in text
    result=await s.handle('실주문연결',ctx,review_id=rid,broker_id='broker-order',confirmation='동일주문')
    assert result['status']=='PENDING' and saved(tmp_path)[rid]['broker_id']=='broker-order'
    b.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['owner','account','disabled','expired','fee','cash','daily_limit'])
async def test_gates_prevent_any_post(tmp_path,change,monkeypatch):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    if change=='owner':
        ctx={**ctx,'user_id':'1554000000000000099'}
    elif change in ('disabled','account'):
        c=read_json(tmp_path/'manual-live.json')
        c['enabled']=False if change=='disabled' else True
        if change=='account':
            c['account_fingerprint']='b'*64
        write_private_json(tmp_path/'manual-live.json',c)
    elif change=='expired':
        s.clock=lambda:NOW+timedelta(seconds=121)
    elif change=='fee':
        b.snapshot.return_value['commissions'][0]['commissionRate']='0.001'
    elif change=='cash':
        b.snapshot.return_value['cash']['cashBuyingPower']='0'
    else:
        data=read_json(tmp_path/'manual-orders.json')
        data['orders']['previous']={**data['orders'][rid],'id':'previous','status':'FILLED',
                                    'required':'1999999','submitted_at':NOW.isoformat()}
        write_private_json(tmp_path/'manual-orders.json',data)
    try:
        result=await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
        assert result['status'] in ('BLOCKED','EXPIRED')
    except ValueError:
        assert change in ('owner','account','disabled')
    b.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_kill_switch_keeps_cancellation_available_and_does_not_cancel_automatically(tmp_path):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    await s.handle('실주문중지',ctx)
    assert not read_json(tmp_path/'manual-live.json')['enabled']
    b.cancel.assert_not_awaited()
    await s.handle('실주문취소',ctx,review_id=rid,confirmation='잔량취소')
    b.cancel.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_timeout_never_resends_and_fill_race_uses_broker_actual_quantity(tmp_path):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    b.cancel.side_effect=OrderUncertain('test')
    with pytest.raises(OrderUncertain):
        await s.handle('실주문취소',ctx,review_id=rid,confirmation='잔량취소')
    assert saved(tmp_path)[rid]['status']=='CANCEL_UNKNOWN'
    await s.handle('실주문취소',ctx,review_id=rid,confirmation='잔량취소')
    b.cancel.assert_awaited_once()
    b.orders['broker-order'].update(status='FILLED',execution={'filledQuantity':'2','averageFilledPrice':'10000'})
    assert (await s.handle('주문조회',ctx,review_id=rid))['status']=='FILLED'


@pytest.mark.asyncio
async def test_limit_and_confirmation_are_required_and_duplicate_preview_does_not_refresh(tmp_path):
    ctx,b,s=setup(tmp_path)
    with pytest.raises(ValueError):
        await s.handle('매수검토',ctx,code='005930',quantity=2)
    rid=await review(s,ctx,tmp_path)
    await review(s,ctx,tmp_path)
    b.snapshot.assert_awaited_once()
    assert len(saved(tmp_path))==1
    with pytest.raises(ValueError,match='EXPLICIT_CANCEL'):
        await s.handle('실주문취소',ctx,review_id=rid,confirmation='네')


@pytest.mark.asyncio
@pytest.mark.parametrize('status',[200,400,401,409,422,429,500])
async def test_wire_contract_never_retries_and_keeps_account_header_out_of_payload(status):
    calls=[]
    payload={'clientOrderId':'manual-'+'a'*24,'symbol':'005930','side':'BUY','orderType':'LIMIT',
             'timeInForce':'DAY','quantity':'2','price':'10000'}
    def handle(request):
        calls.append(request)
        assert request.headers['X-Tossinvest-Account']=='test-account'
        return httpx.Response(status,json={'result':{'orderId':'broker-id','clientOrderId':payload['clientOrderId']}})
    b=ManualBroker({'enabled':True,'account_fingerprint':'test','max_order_krw':1_000_000},settings=SimpleNamespace(toss_account_seq='test-account'))
    b.client=SimpleNamespace(http=httpx.AsyncClient(base_url=TossClient.BASE,transport=httpx.MockTransport(handle)),
                             token=AsyncMock(return_value='test-token'),_request_lock=asyncio.Lock(),_next=0)
    try:
        if status==200:
            assert (await b.submit(payload))['orderId']=='broker-id'
        else:
            error=OrderRejected if status in (400,401,422) else OrderUncertain
            with pytest.raises(error):
                await b.submit(payload)
        assert len(calls)==1 and calls[0].url.path=='/api/v1/orders'
    finally:
        await b.client.http.aclose()


@pytest.mark.asyncio
async def test_unknown_broker_status_and_mismatched_fill_do_not_get_faked(tmp_path):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    b.orders['broker-order']['status']='NEW_UNKNOWN'
    assert (await s.handle('주문조회',ctx,review_id=rid))['status']=='BROKER_UNKNOWN'
    b.orders['broker-order']['symbol']='wrong'
    with pytest.raises(ValueError,match='BROKER_ORDER_MISMATCH'):
        await s.handle('주문조회',ctx,review_id=rid)
    assert saved(tmp_path)[rid]['filled']==0


@pytest.mark.asyncio
async def test_disk_failure_before_intent_never_sends(tmp_path,monkeypatch):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    def fail(*args):
        raise OSError('test disk failure')
    monkeypatch.setattr('backend.app.korean_manual_orders.persist',fail)
    with pytest.raises(OSError):
        await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    b.submit.assert_not_awaited()
    assert saved(tmp_path)[rid]['status']=='PREVIEW'


@pytest.mark.asyncio
async def test_concurrent_confirmation_is_serialized(tmp_path):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    entered,release=asyncio.Event(),asyncio.Event()
    async def delayed(code):
        entered.set()
        await release.wait()
        return snapshot()
    b.snapshot.side_effect=delayed
    first=asyncio.create_task(s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수'))
    await entered.wait()
    try:
        with pytest.raises(ValueError,match='ORDER_REVIEW_BUSY'):
            await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    finally:
        release.set()
        await first
    b.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_control_change_during_quote_check_never_sends(tmp_path):
    ctx,b,s=setup(tmp_path)
    rid=await review(s,ctx,tmp_path)
    async def change(code):
        controls=read_json(tmp_path/'manual-live.json')
        controls['enabled']=False
        write_private_json(tmp_path/'manual-live.json',controls)
        return snapshot()
    b.snapshot.side_effect=change
    with pytest.raises(ValueError,match='MANUAL_CONTROLS_CHANGED'):
        await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    b.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_transport_does_not_retry_or_use_new_id_as_original():
    calls=[]
    def handle(request):
        calls.append(request)
        assert request.url.path=='/api/v1/orders/original-order/cancel'
        assert request.content==b'{}'
        raise httpx.ReadTimeout('test',request=request)
    b=ManualBroker({'enabled':False},settings=SimpleNamespace(toss_account_seq='test-account'))
    b.client=SimpleNamespace(http=httpx.AsyncClient(base_url=TossClient.BASE,transport=httpx.MockTransport(handle)),
                             token=AsyncMock(return_value='test-token'),_request_lock=asyncio.Lock(),_next=0)
    try:
        with pytest.raises(OrderUncertain):
            await b.cancel('original-order')
        assert len(calls)==1
    finally:
        await b.client.http.aclose()


@pytest.mark.asyncio
async def test_discord_live_confirmation_is_private_and_authorized_before_broker(tmp_path):
    from scripts.discord_bot import BriefingClient
    from tests.test_discord_commands import interaction
    ctx,b,s=setup(tmp_path)
    write_private_json(tmp_path/'connection.json',s.config)
    async with BriefingClient(s.config,directory=tmp_path) as client:
        client.manual_orders=s
        msg=interaction(ctx)
        msg.response.defer=AsyncMock()
        msg.edit_original_response=AsyncMock()
        await client.respond(msg,'매수검토',code='005930',quantity=2,limit=10000)
        assert msg.response.defer.call_args.kwargs['ephemeral'] is True
        assert '실제 계좌' in msg.edit_original_response.call_args.kwargs['content']
        assert msg.edit_original_response.call_args.kwargs['allowed_mentions'].to_dict()=={'parse':[]}
        b.submit.assert_not_awaited()
        denied=interaction({**ctx,'user_id':'1554000000000000099'})
        await client.respond(denied,'실주문확인',review_id='a'*16,confirmation='실제매수')
        b.submit.assert_not_awaited()
