"""Auditable observation scores; never valuation or authorization to buy."""

import math
import re
from datetime import date, datetime

VERSION = 'observation-evidence-1.1'


def numeric(value):
    if isinstance(value, bool) or value is None:
        raise ValueError('MISSING_AMOUNT')
    text = str(value).strip().replace(',', '')
    if not re.fullmatch(r'-?\d+(?:\.\d+)?', text):
        raise ValueError('INVALID_AMOUNT')
    result = float(text)
    if not math.isfinite(result):
        raise ValueError('INVALID_AMOUNT')
    return result


def financial_metrics(evidence, cutoff):
    """Use matching cumulative IS amounts; CF/BS use current period amounts."""
    result = {'values': {}, 'missing': [], 'period': None, 'sources': []}
    try:
        period = evidence['period']
        captured = datetime.fromisoformat(period['captured_at'])
        year, report = int(period['year']), period['report_code']
        month, day = {'11011': (12, 31), '11012': (6, 30), '11013': (3, 31), '11014': (9, 30)}[report]
        end = date(year, month, day)
        if (captured.tzinfo is None or captured > cutoff or period['basis'] not in ('CFS', 'OFS')
                or not 0 <= (cutoff.date() - end).days <= 200):
            raise ValueError('STALE_OR_INVALID_PERIOD')
        accounts = evidence['accounts']
        if not isinstance(accounts, list):
            raise ValueError('INVALID_ACCOUNTS')
        # Same-day receipt publication time is not available in financial API data.
        valid = [a for a in accounts if str(a.get('bsns_year')) == str(year)
                 and a.get('reprt_code') == report and a.get('currency') == 'KRW'
                 and re.fullmatch(r'\d{14}', str(a.get('rcept_no', '')))
                 and end < datetime.strptime(a['rcept_no'][:8], '%Y%m%d').date() < cutoff.date()]
        receipts = {a['rcept_no'] for a in valid}
        if len(receipts) != 1:
            raise ValueError('MIXED_OR_MISSING_RECEIPTS')
        result['sources'] = ['https://dart.fss.or.kr/dsaf001/main.do?rcpNo=' + r for r in receipts]
        result['period'] = f"{year}년 { {'11011':'연간','11012':'상반기','11013':'1분기','11014':'3분기 누적'}[report]} · {'연결' if period['basis']=='CFS' else '별도'}"

        def account(ids, statements, field):
            rows = [a for a in valid if a.get('account_id') in ids and a.get('sj_div') in statements]
            if not rows:
                raise ValueError('MISSING_ACCOUNT')
            values = {numeric(a.get(field)) for a in rows}
            if len(values) != 1:
                raise ValueError('CONFLICTING_ACCOUNTS')
            return values.pop()

        current = 'thstrm_amount' if report == '11011' else 'thstrm_add_amount'
        previous = 'frmtrm_amount' if report == '11011' else 'frmtrm_add_amount'
        definitions = {
            'revenue': ({'ifrs-full_Revenue', 'ifrs_Revenue'}, {'IS', 'CIS'}, current),
            'revenue_previous': ({'ifrs-full_Revenue', 'ifrs_Revenue'}, {'IS', 'CIS'}, previous),
            'operating_profit': ({'dart_OperatingIncomeLoss'}, {'IS', 'CIS'}, current),
            'operating_profit_previous': ({'dart_OperatingIncomeLoss'}, {'IS', 'CIS'}, previous),
            'operating_cashflow': ({'ifrs-full_CashFlowsFromUsedInOperatingActivities'}, {'CF'}, 'thstrm_amount'),
            'liabilities': ({'ifrs-full_Liabilities'}, {'BS'}, 'thstrm_amount'),
            'equity': ({'ifrs-full_Equity'}, {'BS'}, 'thstrm_amount'),
        }
        for key, definition in definitions.items():
            try:
                result['values'][key] = account(*definition)
            except (ValueError, TypeError):
                result['missing'].append(key)
        values = result['values']
        for key in ('revenue', 'operating_profit'):
            if key in values and values.get(key + '_previous', 0) > 0:
                values[key + '_yoy_pct'] = (values[key] / values[key + '_previous'] - 1) * 100
        if values.get('equity', 0) > 0 and values.get('liabilities', -1) >= 0:
            values['debt_to_equity_pct'] = values['liabilities'] / values['equity'] * 100
    except (KeyError, ValueError, TypeError, OverflowError):
        result.update(values={}, missing=['재무 기간·통화·접수번호 검증 미완료'], period=None, sources=[])
    return result


def assessment_evidence(note, packet):
    """Bind each qualitative classification to an actual excerpt of a cited original."""
    from backend.app.korean_research import safe_text
    originals = {o['rcept_no']: o.get('text', '') for o in packet['originals']}
    originals.update({n['id']: n.get('text', '') for n in packet.get('news_originals', [])})
    company_filings = {o['rcept_no'] for o in packet['originals']}
    refs = set(note.get('receipts', []) + note.get('news_ids', []))
    output = {}
    for key, allowed in [('catalyst', {'confirmed', 'conditional', 'indirect', 'none', 'unknown'}),
                         ('risk', {'limited', 'moderate', 'high', 'critical', 'unknown'})]:
        item = note.get(key + '_assessment', {})
        level, ref, quote = item.get('level'), item.get('reference'), item.get('excerpt')
        def normalize(s):
            return re.sub(r'\s+', '', s)
        valid = (level in allowed and level != 'unknown' and ref in refs and ref in originals
                 and isinstance(quote, str) and 10 <= len(quote.strip()) <= 250
                 and normalize(quote) in normalize(originals[ref]))
        if valid and key == 'catalyst' and level == 'confirmed' and ref not in company_filings:
            # News or a ministry budget is not a verified company sales contract.
            level = 'conditional'
        output[key] = {'level': level if valid else 'unknown', 'reference': ref if valid else None,
                       'excerpt': quote if valid else None,
                       'reason': safe_text(item.get('reason', '원문 근거 분류 미완료'), 250)}
    output['coverage'] = {'failed_originals': len(packet.get('failures', [])),
                          'omitted_originals': packet.get('omitted_originals', 0)}
    return output


def entry_components(plan):
    """Four continuous, independent 0–5 components, not an order permission.

    Fixed trial anchors: flat trend earns half credit; distance is measured in
    ATR; loss and reward use the already calculated price plan. Missing inputs
    earn no points without erasing other components. No thresholds are fitted.
    """
    def positive(key):
        value = numeric(plan[key])
        if value <= 0:
            raise ValueError('NONPOSITIVE_INPUT')
        return value

    def trend():
        change = (positive('sma20') / positive('sma20_five_sessions_ago') - 1) * 100
        return (change + 5) / 2, f'20일 평균의 5거래일 변화 {change:+.2f}% · -5%→0점, 보합→2.5점, +5%→5점'

    def distance():
        close, low, high, atr = (positive(k) for k in ('close', 'entry_low', 'entry_high', 'atr14'))
        if low > high:
            raise ValueError('INVALID_BAND')
        gap = max(low-close, close-high, 0) / atr
        return 5 * (1-gap/2), f'검토 구간에서 {gap:.2f}ATR 거리 · 구간 안 5점, 2ATR 이상 0점'

    def loss():
        value = numeric(plan['loss_to_stop_pct'])
        if value < 0:
            raise ValueError('INVALID_LOSS')
        return 5 * (16-value) / 12, f'상단~손절선 {value:.2f}% · 4% 이하 5점, 16% 이상 0점'

    def reward():
        value = numeric(plan['reward_risk_after_cost'])
        return 5 * value / 3, f'비용 반영 손익비 {value:.2f}배 · 0배 이하 0점, 3배 이상 5점'

    items = []
    for label, calculate in [('진입·추세', trend), ('진입·가격 거리', distance),
                             ('진입·손실폭', loss), ('진입·손익비', reward)]:
        try:
            score, reason = calculate()
            if not math.isfinite(score):
                raise ValueError('INVALID_SCORE')
            items.append({'name':label, 'max':5, 'score':round(min(5, max(0, score)), 1),
                          'known':True, 'reason':reason})
        except (KeyError, ValueError, TypeError, OverflowError, ZeroDivisionError):
            items.append({'name':label, 'max':5, 'score':0, 'known':False, 'reason':'계산 자료 미확인'})
    return items


def observation_score(stock, row, cutoff):
    if not row['analysis'] or not isinstance(stock.get('scoring_evidence'), dict):
        return None
    evidence = stock['scoring_evidence']
    finance = financial_metrics(stock.get('automated_financial_evidence', {}), cutoff)
    vals = finance['values']
    items, unknown = [], []

    def add(label, maximum, score, known, reason):
        items.append({'name': label, 'max': maximum, 'score': score if known else 0,
                      'known': bool(known), 'reason': reason})
        if not known:
            unknown.append(label)

    catalyst = evidence['catalyst']['level']
    add('재료 확실성', 25, {'confirmed':25,'conditional':15,'indirect':5,'none':0,'unknown':0}[catalyst],
        catalyst != 'unknown', evidence['catalyst']['reason'])
    for key, label in [('revenue', '매출 성장'), ('operating_profit', '영업이익 개선')]:
        previous = vals.get(key + '_previous')
        current = vals.get(key)
        known = previous is not None and current is not None
        # Loss reduction alone is not the same as positive earnings growth.
        positive = known and current > 0 and current > previous
        yoy = vals.get(key + '_yoy_pct')
        reason = (f"전년 동기 대비 {yoy:+.1f}%" if yoy is not None
                  else '전년 동기 대비 흑자 전환' if positive else '흑자 성장 미확인')
        add(label, 5, 5 if positive else 0, known, reason)
    for key, label in [('operating_profit', '영업 흑자'), ('operating_cashflow', '영업 현금흐름')]:
        value = vals.get(key)
        add(label, 5, 5 if value is not None and value > 0 else 0, value is not None,
            f'{value/100_000_000:,.1f}억원' if value is not None else '계정 확인 불가')
    debt = vals.get('debt_to_equity_pct')
    capital_impaired = 'equity' in vals and vals['equity'] <= 0
    add('부채 부담', 5, 5 if debt is not None and debt <= 100 else 2 if debt is not None and debt <= 200 else 0,
        debt is not None or capital_impaired, f'부채비율 {debt:.1f}%' if debt is not None else '자본 0 이하' if capital_impaired else '계정 확인 불가')
    metrics = row['metrics']
    for key, label, lower, upper in [('return_5d_pct','5일 선반영',-5,5),
                                    ('return_20d_pct','20일 선반영',-10,10),
                                    ('sma20_distance_pct','평균선 이격',-5,5)]:
        value = metrics.get(key) if metrics else None
        score = 5 if value is not None and lower <= value <= upper else 2 if value is not None and lower*2 <= value <= upper*2 else 0
        add(label, 5, score, value is not None, f'{value:+.1f}%' if value is not None else '가격 이력 부족')
    plan = row['entry_plan']
    for component in entry_components(plan):
        add(component['name'], component['max'], component['score'], component['known'], component['reason'])
    risk = evidence['risk']['level']
    add('공시 위험', 10, {'limited':10,'moderate':5,'high':0,'critical':0,'unknown':0}[risk],
        risk != 'unknown', evidence['risk']['reason'])
    liquidity = metrics.get('mean_close_times_volume_20d') if metrics else None
    add('유동성', 5, 5 if liquidity is not None and liquidity >= 500_000_000 else 0,
        liquidity is not None, '20일 종가×거래량 평균 5억원 기준 · 공식 거래대금 아님')
    score = round(sum(i['score'] for i in items), 1)
    coverage = sum(i['max'] for i in items if i['known'])
    # A missing catalyst AND missing financial statements must not become a price-only rating.
    if (catalyst == 'unknown' and not vals) or coverage < 40:
        return None
    rating = 5 if score >= 90 else 4 if score >= 75 else 3 if score >= 55 else 2 if score >= 35 else 1
    caps = []

    def cap(maximum, reason):
        nonlocal rating
        rating = min(rating, maximum)
        caps.append(reason + f' · 최대 {maximum}/5')

    if not row['price_verified']:
        cap(4, '가격 외부 교차 확인 전')
    if coverage < 80:
        cap(3 if coverage >= 60 else 2, '평가자료 일부 누락')
    if risk == 'unknown' or evidence['coverage']['failed_originals'] or evidence['coverage']['omitted_originals']:
        cap(3, '공시 위험 검토 범위 제한')
    if risk == 'high':
        cap(2, '중대한 위험')
    if metrics and (metrics['return_5d_pct'] >= 15 or metrics['return_20d_pct'] >= 30):
        cap(3, '최근 급등·선반영 주의')
    if (risk == 'critical' or capital_impaired or row['analysis']['action'] == '추천 제외'
            or plan.get('error_code') in ('TRADING_STATUS_BLOCKED','TRADING_WARNING_PRESENT')):
        cap(1, '추천 제외·거래 위험 또는 자본 위험')
    return {'version': VERSION, 'rating': rating, 'score': score, 'coverage': coverage,
            'entry_score': round(sum(i['score'] for i in items if i['name'].startswith('진입·')), 1),
            'items': items, 'unknown': unknown, 'caps': caps, 'financials': finance,
            'kind': '관찰 우선순위', 'eligible': False}
