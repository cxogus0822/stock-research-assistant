"""US observation rubric with the domestic weights and entry subcomponents."""

from backend.app.korean_scoring import entry_components


def observation_grade(note, originals, plan, financials):
    items, caps = [], []

    def add(name, maximum, score, known, reason):
        items.append({'name': name, 'max': maximum, 'score': score if known else 0,
                      'known': bool(known), 'reason': reason})

    catalyst = note['catalyst']['level']
    reference = note['catalyst']['reference']
    if catalyst == 'confirmed' and originals.get(reference, {}).get('kind') != 'sec_filing':
        catalyst = 'conditional'
    add('재료 확실성', 25, {'confirmed': 25, 'conditional': 15, 'indirect': 5, 'none': 0, 'unknown': 0}[catalyst],
        catalyst != 'unknown', note['catalyst'].get('reason', '원문 근거 분류'))
    metrics = financials.get('metrics', {})
    for key, label in [('revenue', '매출 성장'), ('operating_profit', '영업이익 개선')]:
        m = metrics.get(key, {})
        current, previous = m.get('current', {}).get('value'), m.get('previous', {}).get('value')
        known = current is not None and previous is not None
        add(label, 5, 5 if known and current > 0 and current > previous else 0, known,
            f"전년 동기 대비 {m['yoy_pct']:+.1f}%" if 'yoy_pct' in m else '동일 기간 흑자 개선 여부')
    for key, label in [('operating_profit', '영업 흑자'), ('operating_cashflow', '영업 현금흐름')]:
        value = metrics.get(key, {}).get('current', {}).get('value')
        add(label, 5, 5 if value is not None and value > 0 else 0, value is not None,
            f'${value:,.0f}' if value is not None else '계정 미확인')
    equity = metrics.get('equity', {}).get('current', {})
    liabilities = metrics.get('liabilities', {}).get('current', {})
    impaired = equity.get('value', 1) <= 0
    known = bool(equity and liabilities and equity['end'] == liabilities['end'])
    debt = liabilities['value'] / equity['value'] * 100 if known and equity['value'] > 0 else None
    add('부채 부담', 5, 5 if debt is not None and debt <= 100 else 2 if debt is not None and debt <= 200 else 0,
        known, f'부채/자본 {debt:.1f}%' if debt is not None else '자본 또는 동일 기준일 확인 필요')
    for key, label, low, high in [('change_5d_pct', '5일 선반영', -5, 5),
                                 ('change_20d_pct', '20일 선반영', -10, 10),
                                 ('sma20_distance_pct', '평균선 이격', -5, 5)]:
        value = plan.get(key)
        points = 5 if value is not None and low <= value <= high else 2 if value is not None and low*2 <= value <= high*2 else 0
        add(label, 5, points, value is not None, f'{value:+.1f}%' if value is not None else '시세 미확인')
    items.extend(entry_components(plan))
    risk = note['risk_assessment']['level']
    add('공시 위험', 10, {'limited': 10, 'moderate': 5, 'high': 0, 'critical': 0, 'unknown': 0}[risk],
        risk != 'unknown', note['risk_assessment'].get('reason', '위험 근거'))
    liquidity = plan.get('mean_dollar_volume_20d')
    add('유동성', 5, 5 if liquidity is not None and liquidity >= 1_000_000 else 0, liquidity is not None,
        '최근 20일 종가×거래량 평균 100만 달러 기준 · 성과 미검증 시험 기준')
    total = round(sum(i['score'] for i in items), 1)
    coverage = sum(i['max'] for i in items if i['known'])
    stars = 5 if total >= 90 else 4 if total >= 75 else 3 if total >= 55 else 2 if total >= 35 else 1
    if coverage < 40 or (catalyst == 'unknown' and not metrics):
        stars = None

    def cap(maximum, reason):
        nonlocal stars
        if stars is not None:
            stars = min(stars, maximum)
        caps.append(reason)

    cap(4, '가격 외부 교차 확인 전 · 최대 4/5')
    if coverage < 80:
        cap(3 if coverage >= 60 else 2, '평가자료 일부 누락')
    if risk == 'unknown' or any(a.get('truncated') for a in originals.values()):
        cap(3, '위험 검토 또는 원문 입력 범위 제한')
    if not any(a.get('kind') == 'sec_filing' for a in originals.values()):
        cap(3, '이번 재료의 SEC 원문 교차 검토 전')
    if risk == 'high':
        cap(2, '중대한 위험')
    if plan.get('change_5d_pct', 0) >= 15 or plan.get('change_20d_pct', 0) >= 30:
        cap(3, '최근 급등·선반영 주의')
    if risk == 'critical' or impaired or note['action'] == '추천 제외':
        cap(1, '관찰 제외 또는 자본 위험')
    return {'version': 'us-domestic-aligned-2', 'score': total, 'maximum': 100, 'stars': stars,
            'coverage': coverage, 'items': items, 'caps': caps, 'financials': financials,
            'limit': ' · '.join(caps), 'eligible': False}
