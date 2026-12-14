import pytest

from backend.app.discord_commands import read_json, write_private_json
from tests.test_korean_manual_orders import setup as kr_setup, saved as kr_saved
from tests.test_us_manual_orders import setup as us_setup, saved as us_saved, NOW


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['KR','US'])
@pytest.mark.parametrize('reason', ['WAIT','OUTSIDE_RANGE','CHANGED_PLAN','NO_REBOUND','EXCLUDED'])
async def test_owner_confirmed_orders_not_blocked_by_research_but_never_send_without_confirmation(tmp_path,monkeypatch,market,reason):
    ctx, broker, service = (kr_setup if market == 'KR' else us_setup)(tmp_path)
    code, limit = ('005930','10000') if market == 'KR' else ('NVDA','120.55')
    plan = dict(status='WAIT_TREND',reason='평균선 상승 대기',entry_low=1,entry_high=2,
                no_chase_above=2,stop=1,target=3)
    if reason in ('OUTSIDE_RANGE','NO_REBOUND','CHANGED_PLAN'):
        plan['status'] = 'CONDITIONAL'
    if market == 'KR':
        row = {'entry_plan':plan,'entry_range':None}
        monkeypatch.setattr('backend.app.korean_manual_orders.research_row',lambda *a: row)
        monkeypatch.setattr('backend.app.order_guidance.research_row',lambda *a: row)
    else:
        report = dict(report_type='US_RESEARCH_V1',date='2026-09-29',generated_at=NOW.isoformat(),
                      stocks=[dict(symbol=code,action='추천 제외' if reason=='EXCLUDED' else '관찰',plan=plan)])
        write_private_json(tmp_path/'us-briefing.json',report)
    result = await service.handle('매수검토',ctx,code=code,quantity=2,limit=limit)
    assert result['status'] == 'PREVIEW'
    assert '주문 차단 조건 아님' in result['content']
    ledger = (kr_saved if market == 'KR' else us_saved)(tmp_path)
    rid = next(iter(ledger))
    assert not ledger[rid]['blockers']
    broker.submit.assert_not_awaited()
    if reason == 'CHANGED_PLAN':
        plan.update(status='WAIT_RISK',reason='판단 변경')
        if market == 'US':
            write_private_json(tmp_path/'us-briefing.json',report)
    assert (await service.handle('실주문확인',ctx,review_id=rid,confirmation='실제매수'))['status'] == 'ACCEPTED'
    broker.submit.assert_awaited_once()
    assert broker.submit.call_args.args[0]['price'] == limit
