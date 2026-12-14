"""Versioned conditional pullback plans from completed OHLC bars, not fair values.

Thresholds below are declared trial parameters, not backtested return claims.
Nothing in this module authorizes an order or promotes an investment rating.
"""

import hashlib
import json
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from zoneinfo import ZoneInfo

KST = ZoneInfo('Asia/Seoul')
VERSION = 'kr-pullback-atr-1.0'


def amount(value):
    if isinstance(value, bool):
        raise ValueError('INVALID_PRICE')
    value = Decimal(str(value))
    if not value.is_finite() or value <= 0:
        raise ValueError('INVALID_PRICE')
    return value


def tick(price):
    return Decimal(next(unit for maximum, unit in ((2000, 1), (5000, 5), (20000, 10), (50000, 50),
                                                   (200000, 100), (500000, 500), (float('inf'), 1000)) if price < maximum))


def round_price(price, up=False):
    if price <= 0:
        raise ValueError('NONPOSITIVE_LEVEL')
    step = tick(price)
    result = (price / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * step
    step = tick(result)
    return int((result / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * step)


def normalized(bars, day):
    result, seen = [], set()
    for bar in bars:
        stamp = date.fromisoformat(bar['date'])
        if stamp >= day:
            raise ValueError('CURRENT_OR_FUTURE_BAR')
        if stamp in seen:
            raise ValueError('DUPLICATE_BAR')
        seen.add(stamp)
        row = {k: amount(bar[k]) for k in ('open', 'high', 'low', 'close')}
        if not row['low'] <= min(row['open'], row['close']) <= max(row['open'], row['close']) <= row['high']:
            raise ValueError('INVALID_OHLC')
        row['date'] = stamp
        result.append(row)
    return sorted(result, key=lambda row: row['date'])


def build_entry_plan(stock, decision_at, *, action=None):
    base = {'version': VERSION, 'status': 'UNAVAILABLE', 'mode': 'CONDITIONAL_RESEARCH_ONLY',
            'executable': False, 'reason': '시가·고가·저가 또는 거래 위험 자료가 부족해 가격 계획 계산 대기',
            'horizon_sessions': 20}
    evidence = stock.get('entry_prices')
    if not isinstance(evidence, dict):
        return base
    try:
        if decision_at.tzinfo is None or evidence.get('basis') != 'unadjusted':
            raise ValueError('INVALID_BASIS')
        captured = datetime.fromisoformat(evidence['captured_at'])
        if captured.tzinfo is None or captured > decision_at:
            raise ValueError('INVALID_CAPTURE_TIME')
        day = decision_at.astimezone(KST).date()
        raw, adjusted = normalized(evidence['bars'], day), normalized(stock['bars'], day)
        if len(raw) < 26 or len(adjusted) < 26:
            raise ValueError('LESS_THAN_26_SESSIONS')
        expected = date.fromisoformat(evidence['expected_session'])
        if expected >= day or raw[-1]['date'] != expected or adjusted[-1]['date'] != expected:
            raise ValueError('PREVIOUS_SESSION_MISSING')
        # Avoid mixing a split/reverse-split price basis with tradable won levels.
        adjusted_map = {r['date']: r for r in adjusted}
        if any(r['date'] not in adjusted_map or any(r[k] != adjusted_map[r['date']][k]
               for k in ('open', 'high', 'low', 'close')) for r in raw):
            raise ValueError('CORPORATE_ACTION_OR_PRICE_BASIS_MISMATCH')
        detail = evidence['stock']
        market = detail.get('koreanMarketDetail') or {}
        if (detail.get('symbol') != stock['code'] or detail.get('market') not in ('KOSPI', 'KOSDAQ')
                or detail.get('currency') != 'KRW' or detail.get('status') != 'ACTIVE'
                or detail.get('securityType') != 'STOCK' or detail.get('isCommonShare') is not True
                or market.get('liquidationTrading') is not False or market.get('krxTradingSuspended') is not False
                or (market.get('nxtSupported') and market.get('nxtTradingSuspended') is not False)):
            raise ValueError('TRADING_STATUS_BLOCKED')
        warnings = evidence['warnings']
        if not isinstance(warnings, list):
            raise ValueError('WARNINGS_MISSING')
        if any((not w.get('startDate') or w['startDate'] <= day.isoformat()) and
               (not w.get('endDate') or w['endDate'] >= day.isoformat()) for w in warnings):
            raise ValueError('TRADING_WARNING_PRESENT')
        close = raw[-1]['close']
        sma = sum(r['close'] for r in raw[-20:]) / 20
        old_sma = sum(r['close'] for r in raw[-25:-5]) / 20
        tr = [max(r['high'] - r['low'], abs(r['high'] - p['close']), abs(r['low'] - p['close']))
              for p, r in zip(raw, raw[1:])]
        atr = sum(tr[:14]) / 14
        for value in tr[14:]:
            atr = (atr * 13 + value) / 14
        if atr <= 0:
            raise ValueError('ZERO_VOLATILITY')
        low = round_price(sma - atr * Decimal('.25'), up=True)
        high = round_price(sma + atr * Decimal('.25'))
        stop = round_price(min(min(r['low'] for r in raw[-10:]), Decimal(low) - atr * Decimal('1.5')))
        target = round_price(max(r['high'] for r in raw[-20:]))
        # 0.5% round-trip friction is an explicit stress assumption, not broker fee data.
        # (target - P - .005P) >= 2 * (P - stop + .005P)
        reward_cap = round_price((Decimal(target) + 2 * stop) / Decimal('3.015'))
        ceiling = min(high, reward_cap)
        actual_high = ceiling if ceiling >= low else high
        risk_pct = (Decimal(actual_high) - stop) / actual_high * 100
        status, reason = 'CONDITIONAL', '가격이 구간에 되돌아온 뒤 지지 확인 시에만 검토. 상한 위에서는 추격하지 않음'
        if action == '추천 제외':
            status, reason = 'EXCLUDED', '공시·사업 위험 판단이 추천 제외여서 가격 조건만으로 진입하지 않음'
        elif close < sma or sma <= old_sma:
            status, reason = 'WAIT_TREND', f'종가가 20일 평균 {round_price(sma, up=True):,}원 이상이고 평균선이 5거래일 전보다 상승할 때 재계산'
        elif risk_pct > 8:
            status, reason = 'WAIT_RISK', '계획 손실폭이 8%를 넘어 대기. 변동성이 줄고 지지 구간이 형성되면 재계산'
        elif ceiling < low or target <= high or stop >= low:
            status, reason = 'WAIT_REWARD', f'손익비 부족. 비용 가정 반영 시 {reward_cap:,}원 이하가 필요하지만 현재 지지 검토 구간과 겹치지 않아 대기'
        if action == '관망' and status == 'CONDITIONAL':
            status, reason = 'WAIT_CATALYST', '가격 계획은 계산됐지만 공시·재무 판단이 관망. 종목별 다음 판단 조건 확인 전 진입 대기'
        extra = []
        if risk_pct > 8 and status != 'WAIT_RISK':
            extra.append('계획 손실폭 8% 초과 · 변동성과 지지 구간 재검토 필요')
        if (ceiling < low or target <= high or stop >= low) and status != 'WAIT_REWARD':
            extra.append('왕복 비용 가정 후 손익비 2 미달 · 저항선 대비 진입 가격 재검토 필요')
        if action == '관망' and status != 'WAIT_CATALYST':
            extra.append('공시·재무 판단이 관망 · 사업상 다음 판단 조건 확인 필요')
        risk = Decimal(actual_high - stop) + Decimal(actual_high) * Decimal('.005')
        reward = Decimal(target - actual_high) - Decimal(actual_high) * Decimal('.005')
        return {**base, 'status': status, 'reason': reason, 'additional_reasons': extra, 'basis_date': expected.isoformat(),
                'entry_low': low, 'entry_high': actual_high, 'no_chase_above': actual_high, 'stop': stop, 'target': target,
                'close': float(close), 'sma20': float(sma), 'sma20_five_sessions_ago': float(old_sma),
                'atr14': float(atr), 'low10': float(min(r['low'] for r in raw[-10:])),
                'high20': target, 'reward_risk_after_cost': round(float(reward / risk), 2) if risk > 0 else None,
                'loss_to_stop_pct': round((actual_high - stop) / actual_high * 100, 2),
                'price_check': '동일 토스 출처의 수정·원주가 일치 확인, 외부 출처 교차 검증 전',
                'formula': '구간=20일 평균±0.25ATR, 손절=min(10일 저가,구간 하단−1.5ATR), 목표=20일 고가. 상한은 비용 가정 후 손익비 2 이상으로 제한',
                'assumptions': '0.25·1.5ATR, 손실폭 8%, 손익비 2, 왕복 비용 0.5%는 성과 미검증 시험 설정. 목표는 과거 저항선이며 도달 예측 아님',
                'input_sha256': hashlib.sha256(json.dumps({'entry_prices': evidence, 'bars': stock['bars']},
                                                         sort_keys=True, ensure_ascii=False).encode()).hexdigest()}
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        reasons = {'CORPORATE_ACTION_OR_PRICE_BASIS_MISMATCH': '수정·원주가 차이가 있어 기업행사·가격 기준 확인 후 재계산',
                   'TRADING_WARNING_PRESENT': '거래 유의사항이 있어 가격 계획 제외',
                   'TRADING_STATUS_BLOCKED': '거래정지·종목 상태 확인이 필요해 가격 계획 제외',
                   'PREVIOUS_SESSION_MISSING': '직전 거래일 가격이 없어 최신 자료 수집 후 재계산',
                   'LESS_THAN_26_SESSIONS': '완료된 일봉 26개 미만이어서 가격 계획 대기'}
        return {**base, 'reason': reasons.get(str(exc), base['reason']), 'error_code': str(exc) if str(exc) in reasons else 'INVALID_ENTRY_EVIDENCE'}


def confirmed_rebound(candles, plan, now, *, currency="KRW"):
    """Latest completed five-minute block held the lower band and closed up."""
    from datetime import timedelta
    try:
        boundary = now.astimezone(KST).replace(second=0, microsecond=0)
        boundary -= timedelta(minutes=boundary.minute % 5)
        start = boundary - timedelta(minutes=5)
        selected = {}
        for candle in candles:
            at = datetime.fromisoformat(candle['timestamp'])
            if at.tzinfo is None:
                return False
            at = at.astimezone(KST)
            if start <= at < boundary:
                if at in selected or at.second or at.microsecond or candle.get('currency') != currency:
                    return False
                selected[at] = candle
        expected = [start + timedelta(minutes=i) for i in range(5)]
        if set(selected) != set(expected):
            return False
        rows = [selected[t] for t in expected]
        for r in rows:
            op, hi, lo, cl = (amount(r[k]) for k in ('openPrice', 'highPrice', 'lowPrice', 'closePrice'))
            if not lo <= min(op, cl) <= max(op, cl) <= hi or amount(r['volume']) <= 0:
                return False
        return (min(amount(r['lowPrice']) for r in rows) >= plan['entry_low']
                and plan['entry_low'] <= amount(rows[-1]['closePrice']) <= plan['entry_high']
                and amount(rows[-1]['closePrice']) > amount(rows[0]['openPrice']))
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return False
