from copy import deepcopy
from datetime import datetime

import pytest

from backend.app.korean_research import analysis_input_hash, build_research_report, render_research_report
from backend.app.korean_scoring import (
    assessment_evidence,
    entry_components,
    financial_metrics,
    observation_score,
)
from tests.test_korean_research import bundle

NOW = datetime.fromisoformat('2026-09-29T08:30:00+09:00')


def financials():
    accounts = []
    for code, statement, value, previous in [
        ('ifrs-full_Revenue', 'IS', '150', '100'),
        ('dart_OperatingIncomeLoss', 'IS', '20', '10'),
        ('ifrs-full_CashFlowsFromUsedInOperatingActivities', 'CF', '30', None),
        ('ifrs-full_Liabilities', 'BS', '50', None),
        ('ifrs-full_Equity', 'BS', '100', None),
    ]:
        accounts.append({'account_id':code, 'sj_div':statement, 'rcept_no':'20260814000001',
                         'bsns_year':'2026', 'reprt_code':'11012', 'currency':'KRW',
                         'thstrm_amount':'999' if statement=='IS' else value,
                         'thstrm_add_amount':value if statement=='IS' else None,
                         'frmtrm_amount':'777', 'frmtrm_add_amount':previous})
    return {'accounts':accounts, 'period':{'year':2026, 'report_code':'11012', 'basis':'CFS',
                                          'captured_at':'2026-09-29T08:00:00+09:00'}}


def scoring():
    return {'catalyst':{'level':'confirmed', 'reason':'확정 매출 계약 원문'},
            'risk':{'level':'limited', 'reason':'원문에서 확인한 위험 제한'},
            'coverage':{'failed_originals':0, 'omitted_originals':0}}


def row():
    return {'analysis':{'action':'관찰'}, 'price_verified':True,
            'metrics':{'return_5d_pct':2, 'return_20d_pct':5, 'sma20_distance_pct':1,
                       'mean_close_times_volume_20d':1_000_000_000},
            'entry_plan':{'status':'CONDITIONAL', 'entry_low':100, 'entry_high':102, 'close':101,
                          'atr14':2, 'sma20':100, 'sma20_five_sessions_ago':90,
                          'loss_to_stop_pct':4, 'reward_risk_after_cost':3, 'reason':'조건 충족'}}


def stock():
    return {'scoring_evidence':scoring(), 'automated_financial_evidence':financials()}


def test_financials_use_matching_ytd_not_current_quarter_or_previous_annual():
    f = financial_metrics(financials(), NOW)
    assert f['values']['revenue'] == 150
    assert f['values']['revenue_yoy_pct'] == 50
    assert f['values']['operating_profit_yoy_pct'] == 100
    assert f['values']['operating_cashflow'] == 30
    assert f['values']['debt_to_equity_pct'] == 50
    assert not f['missing'] and '상반기' in f['period']


@pytest.mark.parametrize('change', ['future_capture','same_day_receipt','stale','mixed_receipts','currency'])
def test_unusable_financials_are_not_silently_scored(change):
    e = financials()
    if change == 'future_capture':
        e['period']['captured_at'] = '2026-09-30T08:00:00+09:00'
    elif change == 'same_day_receipt':
        for a in e['accounts']:
            a['rcept_no'] = '20260929000001'
    elif change == 'stale':
        e['period']['year'] = 2025
    elif change == 'mixed_receipts':
        e['accounts'][0]['rcept_no'] = '20260815000001'
    else:
        for a in e['accounts']:
            a['currency'] = 'USD'
    assert financial_metrics(e, NOW)['values'] == {}


def test_missing_cumulative_not_replaced_with_quarter_and_conflicts_do_not_pick_first():
    e = financials()
    e['accounts'][0]['thstrm_add_amount'] = None
    assert 'revenue' not in financial_metrics(e, NOW)['values']
    e = financials()
    e['accounts'].append({**e['accounts'][0], 'sj_div':'CIS', 'thstrm_add_amount':'1'})
    assert 'revenue' not in financial_metrics(e, NOW)['values']


def test_zero_or_loss_baseline_is_not_fabricated_percentage_growth():
    e = financials()
    e['accounts'][1]['frmtrm_add_amount'] = '-10'
    f = financial_metrics(e, NOW)
    assert 'operating_profit_yoy_pct' not in f['values']
    result = observation_score({**stock(), 'automated_financial_evidence':e}, row(), NOW)
    item = next(i for i in result['items'] if i['name']=='영업이익 개선')
    assert item['score']==5 and item['reason']=='전년 동기 대비 흑자 전환'
    e['accounts'][1]['thstrm_add_amount']='-5'
    result = observation_score({**stock(), 'automated_financial_evidence':e}, row(), NOW)
    assert next(i for i in result['items'] if i['name']=='영업이익 개선')['score']==0


def test_perfect_fixture_has_transparent_score_without_buy_authorization():
    result = observation_score(stock(), row(), NOW)
    assert result['score']==100 and result['rating']==5 and result['coverage']==100
    assert sum(i['score'] for i in result['items'])==100
    assert not result['eligible']


def test_missing_data_earns_no_points_and_is_not_renormalized():
    s, r = stock(), row()
    s['automated_financial_evidence'] = {}
    s['scoring_evidence']['risk']['level']='unknown'
    r['entry_plan']={'status':'UNAVAILABLE','reason':'누락'}
    result=observation_score(s,r,NOW)
    assert result['score']==45 and result['coverage']==45 and result['rating']<=2
    s['scoring_evidence']['catalyst']['level']='unknown'
    assert observation_score(s,r,NOW) is None


@pytest.mark.parametrize('case,maximum', [('price',4),('high',2),('critical',1),('excluded',1),('capital',1),('warning',1)])
def test_risk_caps_override_high_raw_score(case,maximum):
    s,r=stock(),row()
    if case=='price':
        r['price_verified']=False
    elif case in ('high','critical'):
        s['scoring_evidence']['risk']['level']=case
    elif case=='excluded':
        r['analysis']['action']='추천 제외'
    elif case=='capital':
        s['automated_financial_evidence']['accounts'][-1]['thstrm_amount']='-1'
    else:
        r['entry_plan']={'status':'UNAVAILABLE','reason':'경고','error_code':'TRADING_WARNING_PRESENT'}
    result=observation_score(s,r,NOW)
    assert result['rating']<=maximum and result['caps']


def test_classifications_require_real_excerpt_and_used_reference():
    text='회사는 공급 계약을 체결하였으며 계약 금액은 100억원이다.'
    packet={'originals':[{'rcept_no':'receipt','text':text}]}
    assessment={'level':'confirmed','reference':'receipt','excerpt':text,'reason':'확정 계약'}
    note={'receipts':['receipt'],'catalyst_assessment':assessment}
    assert assessment_evidence(note,packet)['catalyst']['level']=='confirmed'
    for changed in ({'excerpt':'실제 존재하지 않는 원문을 만들어 쓴다'}, {'reference':'another'}, {'level':'invented'}):
        bad={**note,'catalyst_assessment':{**assessment,**changed}}
        assert assessment_evidence(bad,packet)['catalyst']['level']=='unknown'


def test_saved_star_tampering_and_evidence_changes_cannot_promote_rating():
    data=bundle()
    s=data['stocks'][0]
    s.update(stock())
    s['financials']=None
    s['disclosure_analysis']['input_sha256']=analysis_input_hash(s)
    r=build_research_report(data)
    assert r['all_rows'][0]['rating'] is not None
    assert not r['recommended'] and r['all_rows'][0]['observation_score']
    r['all_rows'][0]['rating']=5
    detail=render_research_report(r,today='2026-09-29',code=s['code'])
    assert '관찰 우선순위' in detail and '⭐ 별점 계산' in detail
    changed=deepcopy(data)
    changed['stocks'][0]['automated_financial_evidence']['accounts'][0]['thstrm_add_amount']='999999'
    assert build_research_report(changed)['all_rows'][0]['rating'] is None


def test_news_confirmation_does_not_get_company_filing_weight():
    text='회사는 공급 계약을 체결하였다고 언론을 통해 밝혔다.'
    packet={'originals':[], 'news_originals':[{'id':'news1','text':text}]}
    note={'news_ids':['news1'], 'catalyst_assessment':{
        'level':'confirmed','reference':'news1','excerpt':text,'reason':'계약 보도'}}
    assert assessment_evidence(note,packet)['catalyst']['level']=='conditional'


def test_annual_accounts_use_annual_comparatives_not_ytd_fields():
    e=financials()
    e['period'].update(year=2025,report_code='11011',captured_at='2026-03-29T08:00:00+09:00')
    for a in e['accounts']:
        a.update(bsns_year='2025',reprt_code='11011',rcept_no='20260320000001')
    result=financial_metrics(e, datetime.fromisoformat('2026-03-29T08:30:00+09:00'))
    assert result['values']['revenue']==999
    assert result['values']['revenue_previous']==777


def test_entry_components_give_partial_credit_without_wait_status_cap():
    r = row()
    r['entry_plan'].update(status='WAIT_RISK', sma20_five_sessions_ago=100,
                           loss_to_stop_pct=10, reward_risk_after_cost=1.5)
    result = observation_score(stock(), r, NOW)
    # Flat trend 2.5 + inside band 5 + 10% loss 2.5 + 1.5R 2.5.
    assert result['entry_score'] == 12.5
    assert result['score'] == 92.5 and result['rating'] == 5
    assert not result['eligible']
    assert not any('진입 조건' in c for c in result['caps'])
    assert r['entry_plan']['status'] == 'WAIT_RISK'


def test_changing_only_action_status_never_changes_numeric_entry_evaluation():
    s, r = stock(), row()
    baseline = observation_score(s, r, NOW)
    for status in ['WAIT_TREND', 'WAIT_REWARD', 'WAIT_RISK', 'WAIT_CATALYST']:
        r['entry_plan']['status'] = status
        actual = observation_score(s, r, NOW)
        assert actual['entry_score'] == baseline['entry_score']
        assert actual['rating'] == baseline['rating']
        assert not actual['eligible']


@pytest.mark.parametrize('key,values,ascending', [
    ('sma20', [90, 94.9, 95, 99.9, 100, 100.1, 105, 110], True),
    ('loss_to_stop_pct', [0, 4, 7.9, 8, 8.1, 10, 16, 20], False),
    ('reward_risk_after_cost', [-1, 0, 1, 1.99, 2, 2.01, 3, 5], True),
    ('close', [102, 102.1, 103, 104, 106, 110], False),
])
def test_entry_component_monotonicity_and_old_boundaries_do_not_erase_points(key,values,ascending):
    p = row()['entry_plan']
    p['sma20_five_sessions_ago'] = 100
    scores = []
    for value in values:
        p[key] = value
        items = entry_components(p)
        assert all(0 <= i['score'] <= 5 for i in items)
        scores.append(round(sum(i['score'] for i in items), 1))
    assert scores == sorted(scores, reverse=not ascending)
    if key == 'loss_to_stop_pct':
        assert scores[3] - scores[4] <= .1 + 1e-9
    if key == 'reward_risk_after_cost':
        assert scores[4] - scores[3] <= .1 + 1e-9


@pytest.mark.parametrize('bad', [None, 'NaN', 'Infinity', True, 'bad'])
def test_one_invalid_component_does_not_erase_other_components(bad):
    p = row()['entry_plan']
    p['reward_risk_after_cost'] = bad
    items = entry_components(p)
    assert sum(i['score'] for i in items) == 15
    assert sum(i['max'] for i in items if i['known']) == 15
    assert not items[-1]['known']


def test_extreme_crash_or_chase_is_not_rewarded_as_early_entry():
    for close in [90, 115]:
        p = row()['entry_plan']
        p['close'] = close
        item = next(i for i in entry_components(p) if i['name']=='진입·가격 거리')
        assert item['score'] == 0
