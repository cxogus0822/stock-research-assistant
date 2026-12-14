from datetime import datetime

import pytest

from backend.app.korean_research import KST
from backend.app.us_briefing import evidence_grade, original_excerpt
from backend.app.us_sec import filing_original, index_filings, normalize_financials, ticker_mapping


def test_sec_mapping_and_whole_market_index_are_not_fixed_watchlist():
    universe = {'ABC': {}, 'BRK.B': {}, 'XYZ': {}}
    mapping = ticker_mapping({'fields': ['cik', 'name', 'ticker', 'exchange'],
                              'data': [[10, 'ABC', 'ABC', 'Nasdaq'], [20, 'BRK', 'BRK-B', 'NYSE'],
                                       [30, 'Outside', 'OUT', 'Nasdaq']]}, universe)
    assert mapping == {'10': ['ABC'], '20': ['BRK.B']}
    raw = ('CIK|Company Name|Form Type|Date Filed|File Name\n'
           '10|ABC|8-K|20260928|edgar/data/10/0000000010-26-000001.txt\n'
           '20|BRK|10-Q|2026-09-28|edgar/data/20/0000000020-26-000001.txt\n'
           '30|Outside|8-K|20260928|edgar/data/30/0000000030-26-000001.txt\n'
           '10|ABC|4|20260928|edgar/data/10/0000000010-26-000002.txt').encode()
    day = datetime(2026, 9, 28).date()
    rows = index_filings(raw, mapping, day, day)
    assert len(rows) == 2
    assert {r['symbols'][0] for r in rows} == {'ABC', 'BRK.B'}


def test_sec_original_acceptance_time_and_exhibits():
    raw = b'''<ACCEPTANCE-DATETIME>20260928163000
<DOCUMENT><TYPE>8-K
<TEXT><html><body><p>Item 2.02 Quarterly results.</p><ix:hidden>hidden misleading data</ix:hidden></body></html></TEXT></DOCUMENT>
<DOCUMENT><TYPE>EX-99.1
<TEXT><html><p>Revenue grew 20 percent in the quarter.</p></html></TEXT></DOCUMENT>
<DOCUMENT><TYPE>GRAPHIC
<TEXT>image noise</TEXT></DOCUMENT>'''
    filing = {'form': '8-K', 'accession': '0000000010-26-000001', 'cik': '10', 'symbols': ['ABC'],
              'filing_date': '2026-09-28', 'url': 'https://www.sec.gov/Archives/edgar/data/10/x.txt'}
    row = filing_original(raw, filing, datetime(2026, 9, 29, 18, tzinfo=KST))
    assert 'Revenue grew' in row['text']
    assert 'hidden misleading' not in row['text'] and 'image noise' not in row['text']
    assert row['published_at'] == '2026-09-28T16:30:00-04:00'
    with pytest.raises(ValueError, match='AFTER_CUTOFF'):
        filing_original(raw, filing, datetime(2026, 9, 28, 18, tzinfo=KST))


def fact(value, start, end, filed='2026-08-01'):
    return {'val': value, 'start': start, 'end': end, 'filed': filed,
            'form': '10-Q', 'accn': '0000000010-26-000001'}


def test_financials_compare_quarter_with_quarter_and_keep_cashflow_ytd_separate():
    payload = {'cik': 10, 'facts': {'us-gaap': {
        'Revenues': {'units': {'USD': [fact(120, '2026-04-01', '2026-06-30'),
                                     fact(220, '2026-01-01', '2026-06-30'),
                                     fact(100, '2025-04-01', '2025-06-30'),
                                     fact(180, '2025-01-01', '2025-06-30'),
                                     fact(999, '2026-07-01', '2026-09-28', '2026-09-29')]}},
        'NetCashProvidedByUsedInOperatingActivities': {'units': {'USD': [fact(30, '2026-01-01', '2026-06-30')]}},
    }}}
    out = normalize_financials(payload, datetime(2026, 9, 29, 18, tzinfo=KST))
    revenue = out['metrics']['revenue']
    assert revenue['current']['value'] == 120
    assert revenue['previous']['value'] == 100
    assert revenue['yoy_pct'] == 20
    assert revenue['current']['days'] == 91
    assert out['metrics']['operating_cashflow']['current']['days'] == 181
    assert 'operating_profit' in out['missing']


def test_missing_or_stale_financials_do_not_invent_points():
    payload = {'facts': {'us-gaap': {'Revenues': {'units': {'USD': [fact(10, '2025-01-01', '2025-03-31')]}}}}}
    assert not normalize_financials(payload, datetime(2026, 9, 29, 18, tzinfo=KST))['metrics']


def test_domestic_weights_known_financials_and_conditional_price_are_separate():
    note = {'ids': ['sec-real'], 'action': '관찰',
            'catalyst': {'level': 'confirmed', 'reference': 'sec-real', 'excerpt': 'signed a binding supply contract', 'reason': '계약'},
            'risk_assessment': {'level': 'moderate', 'reference': 'sec-real', 'excerpt': 'customer concentration is a risk', 'reason': '고객 집중'}}
    originals = {'sec-real': {'kind': 'sec_filing', 'text': 'signed a binding supply contract; customer concentration is a risk'}}
    metrics = {k: {'current': {'value': 120, 'end': '2026-06-30'}, 'previous': {'value': 100}, 'yoy_pct': 20}
               for k in ('revenue', 'operating_profit', 'operating_cashflow', 'equity', 'liabilities')}
    plan = {'status': 'WAIT', 'change_5d_pct': 1, 'change_20d_pct': 2, 'sma20_distance_pct': 1,
            'sma20': 100, 'sma20_five_sessions_ago': 99, 'entry_low': 99, 'entry_high': 101,
            'close': 100, 'atr14': 2, 'loss_to_stop_pct': 4, 'reward_risk_after_cost': 3,
            'mean_dollar_volume_20d': 3_000_000}
    grade = evidence_grade(note, originals, plan, {'metrics': metrics})
    assert sum(i['max'] for i in grade['items']) == 100
    assert grade['stars'] == 4  # External price comparison cap; WAIT itself imposes no cap.
    assert grade['coverage'] == 100
    assert not grade['eligible']
    missing = evidence_grade(note, originals, plan)
    assert missing['coverage'] == 75
    assert missing['score'] == grade['score'] - 25
    assert missing['stars'] <= 3
    originals['sec-real']['kind'] = 'news'
    secondary = evidence_grade(note, originals, plan, {'metrics': metrics})
    assert secondary['stars'] <= 3
    assert secondary['items'][0]['score'] == 15


def test_sec_discovery_excerpt_reaches_event_item_past_cover():
    article = {'kind': 'sec_filing', 'text': 'Cover boilerplate. ' * 1000 + 'Item 2.02 Revenue grew. ' * 100}
    assert original_excerpt(article).startswith('Item 2.02')
