import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_manual_broker import ManualBroker, OrderUncertain
from backend.app.korean_research import instant
from backend.app.order_reservations import next_open
from tests.test_korean_manual_orders import setup as kr_setup
from tests.test_us_manual_orders import setup as us_setup


def setup(tmp_path, market):
    ctx, b, s = (us_setup if market == 'US' else kr_setup)(tmp_path)
    original = deepcopy(b.snapshot.return_value)
    cal = original['calendar']
    regular = cal['today']['regularMarket'] if market=='US' else cal['today']['integrated']['regularMarket']
    opening = instant(regular['startTime'])
    clock = [opening-timedelta(hours=1)]
    s.clock = lambda:clock[0]
    upcoming = deepcopy(cal['today'])
    upcoming['date'] = (opening+timedelta(days=1)).date().isoformat()
    # US calendar labels use NY; the next day date still equals opening's KST date here.
    session = upcoming['regularMarket'] if market=='US' else upcoming['integrated']['regularMarket']
    for key in session:
        if session[key]: session[key] = (instant(session[key])+timedelta(days=1)).isoformat()
    cal['nextBusinessDay'] = upcoming
    b.reservation_snapshot = AsyncMock(return_value=dict(stocks=[original['stock']],calendar=cal,
        commissions=original['commissions'],cash=original['cash'],warnings=[]))
    async def fresh(code):
        snap = deepcopy(original)
        for row in (snap['prices'][0],snap['book']): row['timestamp'] = clock[0].isoformat()
        snap['cash_at'] = clock[0].isoformat()
        if 'limits' in snap: snap['limits']['timestamp'] = clock[0].isoformat()
        return snap
    b.snapshot.side_effect = fresh
    return ctx,b,s,clock,opening


def saved(s):
    return read_json(s.directory/'manual-orders.json')['orders']


async def reserve(s,ctx, *, confirm=True):
    code,limit = ('NVDA','120.55') if s.currency=='USD' else ('005930','10000')
    result = await s.handle('매수검토',ctx,code=code,quantity=2,limit=limit,reserve=True)
    assert result['status']=='RESERVATION_PREVIEW' and '예약매수' in result['content']
    rid = list(saved(s))[-1]
    if confirm:
        result = await s.handle('실주문확인',ctx,review_id=rid,confirmation='예약매수')
        assert result['status']=='RESERVED'
    return rid


@pytest.mark.asyncio
@pytest.mark.parametrize('market',['KR','US'])
async def test_default_preopen_review_becomes_confirmable_reservation(tmp_path,market):
    ctx,b,s,clock,opening=setup(tmp_path,market)
    code,limit=('NVDA','120.55') if market=='US' else ('005930','10000')
    result=await s.handle('매수검토',ctx,code=code,quantity=2,limit=limit,reserve=None)
    assert result['status']=='RESERVATION_PREVIEW'
    assert '예약매수' in result['content']
    rid=list(saved(s))[-1]
    assert saved(s)[rid]['reservation']['open_at']==opening.isoformat()
    b.submit.assert_not_awaited()
    b.snapshot.assert_not_awaited()
    assert (await s.handle('실주문확인',ctx,review_id=rid,confirmation='예약매수'))['status']=='RESERVED'
    clock[0]=opening+timedelta(seconds=2)
    await s.process_reservations()
    b.submit.assert_awaited_once()
    assert saved(s)[rid]['status']=='ACCEPTED'


@pytest.mark.asyncio
@pytest.mark.parametrize('market',['KR','US'])
async def test_default_review_during_regular_session_is_immediate(tmp_path,market):
    ctx,b,s,clock,opening=setup(tmp_path,market)
    clock[0]=opening+timedelta(minutes=1)
    code,limit=('NVDA','120.55') if market=='US' else ('005930','10000')
    result=await s.handle('매수검토',ctx,code=code,quantity=2,limit=limit,reserve=None)
    assert result['status']!='RESERVATION_PREVIEW'
    assert saved(s)[list(saved(s))[-1]].get('execution_mode')!='OPEN'
    b.submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('market',['KR','US'])
async def test_explicit_confirmation_restart_next_open_exactly_one_order(tmp_path,market):
    ctx,b,s,clock,opening = setup(tmp_path,market)
    rid = await reserve(s,ctx,confirm=False)
    with pytest.raises(ValueError,match='EXPLICIT_RESERVATION'):
        await s.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수')
    await s.process_reservations()
    b.submit.assert_not_awaited()
    await s.handle('실주문확인',ctx,review_id=rid,confirmation='예약매수')
    await s.handle('실주문확인',ctx,review_id=rid,confirmation='예약매수')
    await s.process_reservations()
    b.snapshot.assert_not_awaited()
    # A restarted bot reads the durable user confirmation and preserves the exact limit.
    s = type(s)(s.config,tmp_path,broker_factory=lambda c:b,clock=lambda:clock[0])
    clock[0] = opening+timedelta(seconds=2)
    async def submit(payload):
        assert saved(s)[rid]['status']=='SUBMITTING'
        assert payload['price']==('120.55' if market=='US' else '10000')
        assert payload['quantity']=='2' and payload['side']=='BUY' and payload['orderType']=='LIMIT'
        return {'orderId':'broker-order'}
    b.submit.side_effect = submit
    await s.process_reservations()
    assert saved(s)[rid]['status']=='ACCEPTED'
    await s.process_reservations()
    await s.handle('실주문확인',ctx,review_id=rid,confirmation='예약매수')
    b.submit.assert_awaited_once()
    assert (await s.handle('주문조회',ctx,review_id=rid))['status']=='PENDING'


@pytest.mark.asyncio
@pytest.mark.parametrize('market',['KR','US'])
@pytest.mark.parametrize('failure',[OrderUncertain('test'),asyncio.CancelledError()])
async def test_uncertain_scheduled_submission_never_retries(tmp_path,market,failure):
    ctx,b,s,clock,opening = setup(tmp_path,market)
    rid = await reserve(s,ctx)
    clock[0] = opening+timedelta(seconds=2)
    b.submit.side_effect = failure
    try:
        await s.process_reservations()
    except asyncio.CancelledError:
        pass
    assert saved(s)[rid]['status']=='UNKNOWN'
    await s.process_reservations()
    b.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('market',['KR','US'])
@pytest.mark.parametrize('gate',['expired','disabled','account','owner','fee','daily','no_confirmation'])
async def test_reservations_fail_closed_without_post(tmp_path,market,gate):
    ctx,b,s,clock,opening = setup(tmp_path,market)
    rid = await reserve(s,ctx,confirm=gate!='no_confirmation')
    clock[0] = opening+timedelta(seconds=2)
    if gate=='expired':
        clock[0] = opening+timedelta(minutes=16)
    elif gate in ('disabled','account'):
        controls = read_json(s.directory/'manual-live.json')
        if gate=='disabled': controls['enabled']=False
        else: controls['account_fingerprint']='b'*64
        write_private_json(s.directory/'manual-live.json',controls)
    elif gate=='owner':
        s.config={**s.config,'owner_user_id':'1554000000000000099'}
    elif gate=='fee':
        original = b.snapshot.side_effect
        async def fee(code):
            snap = await original(code)
            snap['commissions'][0]['commissionRate']='.01'
            return snap
        b.snapshot.side_effect=fee
    elif gate=='daily':
        ledger=read_json(s.directory/'manual-orders.json')
        ledger['orders']['other']={**ledger['orders'][rid],'id':'other','status':'FILLED',
            'required':'999' if market=='US' else '1999999','submitted_at':clock[0].isoformat()}
        write_private_json(s.directory/'manual-orders.json',ledger)
    await s.process_reservations()
    b.submit.assert_not_awaited()
    assert saved(s)[rid]['status'] not in ('ACCEPTED','SUBMITTING','UNKNOWN')


@pytest.mark.asyncio
@pytest.mark.parametrize('market',['KR','US'])
async def test_cash_and_quotes_can_recover_before_deadline_without_changing_price(tmp_path,market):
    ctx,b,s,clock,opening=setup(tmp_path,market)
    b.reservation_snapshot.return_value['cash']['cashBuyingPower']='0'
    rid=await reserve(s,ctx)
    assert '현재 현금 부족' in (await s.handle('주문조회',ctx,review_id=rid))['content']
    original=b.snapshot.side_effect
    async def bad(code):
        snap=await original(code)
        snap['cash']['cashBuyingPower']='0'
        snap['prices'][0]['timestamp']=(clock[0]-timedelta(minutes=10)).isoformat()
        return snap
    b.snapshot.side_effect=bad
    clock[0]=opening+timedelta(seconds=2)
    await s.process_reservations()
    assert saved(s)[rid]['status']=='RESERVED' and saved(s)[rid]['blockers']
    b.submit.assert_not_awaited()
    async def good(code):
        snap=await original(code)
        snap['cash']['cashBuyingPower']='1000' if market=='US' else '1000000'
        return snap
    b.snapshot.side_effect=good
    clock[0]+=timedelta(minutes=1)
    await s.process_reservations()
    assert saved(s)[rid]['status']=='ACCEPTED'
    b.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('market',['KR','US'])
@pytest.mark.parametrize('stop',['cancel','stop'])
async def test_cancel_or_stop_prevents_future_order_without_broker_cancel(tmp_path,market,stop):
    ctx,b,s,clock,opening=setup(tmp_path,market)
    rid=await reserve(s,ctx)
    if stop=='cancel':
        await s.handle('실주문취소',ctx,review_id=rid,confirmation='잔량취소')
    else:
        await s.handle('실주문중지',ctx)
    clock[0]=opening+timedelta(seconds=2)
    await s.process_reservations()
    assert saved(s)[rid]['status']=='CANCELED'
    b.submit.assert_not_awaited()
    b.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_commitments_share_daily_budget_with_immediate_orders(tmp_path):
    ctx,b,s,clock,opening=setup(tmp_path,'US')
    await reserve(s,ctx)
    # Four reservations fit, the fifth would exceed $1,000 including fees.
    for n in range(1,5):
        c={**ctx,'interaction_id':str(int(ctx['interaction_id'])+n)}
        rid=await reserve(s,c,confirm=False)
        result=await s.handle('실주문확인',c,review_id=rid,confirmation='예약매수')
        assert result['status']==('RESERVED' if n<4 else 'BLOCKED')
    clock[0]=opening+timedelta(seconds=2)
    c={**ctx,'interaction_id':str(int(ctx['interaction_id'])+10)}
    await s.handle('매수검토',c,code='NVDA',quantity=2,limit='120.55')
    rid=list(saved(s))[-1]
    assert (await s.handle('실주문확인',c,review_id=rid,confirmation='실제매수'))['status']=='BLOCKED'
    b.submit.assert_not_awaited()


def test_calendar_dst_holiday_and_next_session():
    winter={'today':{'date':'2026-12-01','regularMarket':None},'nextBusinessDay':{'date':'2026-12-02',
        'regularMarket':{'startTime':'2026-12-02T23:30:00+09:00','endTime':'2026-12-03T06:00:00+09:00'}}}
    now=instant('2026-12-01T21:00:00+09:00')
    window=next_open({'calendar':winter},'USD',now)
    assert window['open_at']=='2026-12-02T23:30:00+09:00'
    assert window['deadline']=='2026-12-02T23:45:00+09:00'


@pytest.mark.asyncio
async def test_reservation_preview_transport_is_only_get_and_uses_currency():
    b=ManualBroker({},settings=SimpleNamespace())
    b.client=SimpleNamespace(get=AsyncMock(return_value={}))
    await b.reservation_snapshot('NVDA','USD')
    paths=[call.args[0] for call in b.client.get.call_args_list]
    assert paths==['stocks','market-calendar/US','commissions','buying-power','stocks/NVDA/warnings']
    assert b.client.get.call_args_list[3].args[1]=={'currency':'USD'}


@pytest.mark.asyncio
async def test_reservation_confirmation_must_happen_before_preview_expiry(tmp_path):
    ctx,b,s,clock,opening=setup(tmp_path,'US')
    rid=await reserve(s,ctx,confirm=False)
    clock[0]+=timedelta(seconds=121)
    result=await s.handle('실주문확인',ctx,review_id=rid,confirmation='예약매수')
    assert result['status']=='EXPIRED'
    clock[0]=opening+timedelta(seconds=2)
    await s.process_reservations()
    b.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_reservation_confirm_catches_control_change_during_read(tmp_path):
    ctx,b,s,clock,opening=setup(tmp_path,'US')
    rid=await reserve(s,ctx,confirm=False)
    async def stop(*args):
        controls=read_json(s.directory/'manual-live.json')
        controls['enabled']=False
        write_private_json(s.directory/'manual-live.json',controls)
        return b.reservation_snapshot.return_value
    b.reservation_snapshot.side_effect=stop
    with pytest.raises(ValueError,match='MANUAL_CONTROLS_CHANGED'):
        await s.handle('실주문확인',ctx,review_id=rid,confirmation='예약매수')
    assert saved(s)[rid]['status']=='RESERVATION_PREVIEW'
    b.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_unknown_order_blocks_reservation_submission(tmp_path):
    ctx,b,s,clock,opening=setup(tmp_path,'US')
    rid=await reserve(s,ctx)
    ledger=read_json(s.directory/'manual-orders.json')
    ledger['orders']['unknown']={**ledger['orders'][rid],'id':'unknown','status':'UNKNOWN'}
    write_private_json(s.directory/'manual-orders.json',ledger)
    clock[0]=opening+timedelta(seconds=2)
    await s.process_reservations()
    assert saved(s)[rid]['status']=='RESERVED' and '접수 여부 불명' in str(saved(s)[rid]['blockers'])
    b.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_discord_reservation_option_routes_without_sending_and_autocomplete_includes_draft(tmp_path):
    from scripts.discord_bot import BriefingClient
    from backend.app.discord_choices import Choices
    from tests.test_discord_commands import interaction
    ctx,b,s,clock,opening=setup(tmp_path,'US')
    config={**s.config,'channel_id':'1554000000000000002'}
    write_private_json(tmp_path/'connection.json',config)
    async with BriefingClient(config,directory=tmp_path) as client:
        client.us_manual_orders=s
        cmd=client.tree.get_command('매수검토',guild=client.target_guild)
        option=next(o for o in cmd.to_dict(client.tree)['options'] if o['name']=='장시작예약')
        assert option['type']==5 and option.get('required') is False
        msg=interaction(ctx)
        msg.response.defer=AsyncMock()
        msg.edit_original_response=AsyncMock()
        await client.respond(msg,'매수검토',code='NVDA',quantity=2,limit='120.55',reserve=True)
        text=msg.edit_original_response.call_args.kwargs['content']
        assert '예약매수' in text and len(text)<2000
        rid=list(saved(s))[-1]
        assert Choices(config,tmp_path).orders(ctx,'',command='실주문확인',now=clock[0])[0][1]==rid
        b.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_worker_checks_both_markets_only_with_unchanged_config(tmp_path,monkeypatch):
    from scripts.discord_bot import BriefingClient
    ctx,b,s,clock,opening=setup(tmp_path,'US')
    config={**s.config,'channel_id':'1554000000000000002'}
    write_private_json(tmp_path/'connection.json',config)
    async with BriefingClient(config,directory=tmp_path) as client:
        client.is_ready=lambda:True
        client.manual_orders.process_reservations=AsyncMock()
        client.us_manual_orders.process_reservations=AsyncMock()
        async def stop(delay):
            raise asyncio.CancelledError()
        monkeypatch.setattr('scripts.discord_bot.asyncio.sleep',stop)
        with pytest.raises(asyncio.CancelledError):
            await client.reservation_loop()
        client.manual_orders.process_reservations.assert_awaited_once()
        client.us_manual_orders.process_reservations.assert_awaited_once()
        assert read_json(tmp_path/'reservation-runtime.json')['status']=='RUNNING'
        changed={**config,'us_schedule_enabled':not config['us_schedule_enabled']}
        write_private_json(tmp_path/'connection.json',changed)
        with pytest.raises(asyncio.CancelledError):
            await client.reservation_loop()
        client.manual_orders.process_reservations.assert_awaited_once()
        client.us_manual_orders.process_reservations.assert_awaited_once()
        assert read_json(tmp_path/'reservation-runtime.json')['status']=='CONFIG_CHANGED_RESTART_REQUIRED'
