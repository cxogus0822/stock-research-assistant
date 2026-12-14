from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from backend.app.korean_entry_plan import KST, build_entry_plan, confirmed_rebound, round_price

NOW = datetime(2026, 9, 29, 10, tzinfo=KST)


def stock():
    bars = []
    for i in range(70):
        close = 10000 if i < 50 else 10400
        bars.append({'date': (NOW.date() - timedelta(days=70-i)).isoformat(), 'open': close,
                     'high': 11400 if i == 50 else close + 50, 'low': close - 50, 'close': close, 'volume': 100000})
    return {'code': '005930', 'bars': deepcopy(bars), 'entry_prices': {'bars': bars, 'basis': 'unadjusted',
        'expected_session': '2026-09-28', 'captured_at': NOW.isoformat(), 'warnings': [],
        'stock': {'symbol': '005930', 'market': 'KOSPI', 'currency': 'KRW', 'status': 'ACTIVE',
                  'securityType': 'STOCK', 'isCommonShare': True,
                  'koreanMarketDetail': {'liquidationTrading': False, 'krxTradingSuspended': False, 'nxtSupported': False}}}}


def test_numeric_plan_has_evidence_boundaries_risk_and_no_order_permission():
    plan = build_entry_plan(stock(), NOW, action='관찰')
    assert plan['status'] == 'CONDITIONAL'
    assert plan['stop'] < plan['entry_low'] <= plan['entry_high'] < plan['target']
    assert plan['no_chase_above'] == plan['entry_high'] and plan['reward_risk_after_cost'] >= 2
    assert plan['loss_to_stop_pct'] <= 8 and plan['executable'] is False
    assert plan['input_sha256'] and plan['version'] == 'kr-pullback-atr-1.0'
    # Independent ATR calculation on the manufactured jump series, not a success-rate claim.
    raw = stock()['bars']
    true_ranges = [max(b['high'] - b['low'], abs(b['high']-a['close']), abs(b['low']-a['close'])) for a,b in zip(raw,raw[1:])]
    atr = sum(true_ranges[:14]) / 14
    for value in true_ranges[14:]:
        atr = (atr * 13 + value) / 14
    assert plan['atr14'] == pytest.approx(atr)


@pytest.mark.parametrize('change', [
    lambda s: s['bars'][-1].update(close=9999),
    lambda s: s['entry_prices']['bars'][-1].update(low=20000),
    lambda s: s['entry_prices']['bars'][-1].update(high='NaN'),
    lambda s: s['entry_prices'].update(expected_session='2026-09-27'),
    lambda s: s['entry_prices']['bars'].append(deepcopy(s['entry_prices']['bars'][-1])),
    lambda s: s['entry_prices']['bars'][-1].update(date='2026-09-29'),
    lambda s: s['entry_prices']['warnings'].append({'warningType': 'NEW_UNKNOWN_WARNING'}),
    lambda s: s['entry_prices']['stock']['koreanMarketDetail'].update(krxTradingSuspended=True),
    lambda s: s['entry_prices'].update(captured_at=(NOW+timedelta(minutes=1)).isoformat()),
])
def test_corrupt_stale_adjusted_mismatched_or_halted_prices_do_not_get_levels(change):
    s = stock()
    change(s)
    p = build_entry_plan(s, NOW)
    assert p['status'] == 'UNAVAILABLE' and 'entry_low' not in p


def test_business_exclusion_and_watch_are_not_overridden_by_technical_prices():
    assert build_entry_plan(stock(), NOW, action='추천 제외')['status'] == 'EXCLUDED'
    assert build_entry_plan(stock(), NOW, action='관망')['status'] == 'WAIT_CATALYST'
    s = stock()
    for data in (s['bars'],s['entry_prices']['bars']):
        data[-1].update(open=9500,high=9600,low=9400,close=9500)
    p = build_entry_plan(s, NOW, action='우선 관찰')
    assert p['status'] == 'WAIT_TREND' and p['entry_low'] <= p['entry_high']


def test_tick_rounding_preserves_legal_levels_across_brackets():
    assert round_price(Decimal('1999.9'), up=True) == 2000
    assert round_price(Decimal('4999.9')) == 4995
    assert round_price(Decimal('49999.9'), up=True) == 50000


def minutes():
    return [{'timestamp': (NOW-timedelta(minutes=5-i)).isoformat(), 'currency':'KRW',
             'openPrice': 10000, 'lowPrice':9990, 'highPrice':10020, 'closePrice':10010, 'volume':100} for i in range(5)]


def test_entry_confirmation_uses_only_complete_five_minute_block():
    plan = {'entry_low': 9950, 'entry_high': 10050}
    candles=minutes()
    assert confirmed_rebound(candles,plan,NOW)
    assert not confirmed_rebound(candles[:-1],plan,NOW)
    assert not confirmed_rebound(candles+[candles[-1]],plan,NOW)
    candles[-1]['timestamp'] = NOW.isoformat()
    assert not confirmed_rebound(candles,plan,NOW)
    candles = minutes()
    candles[0]['lowPrice'] = 9900
    assert not confirmed_rebound(candles,plan,NOW)
