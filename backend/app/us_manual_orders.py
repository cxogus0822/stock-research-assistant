"""Human-confirmed USD limit buys, isolated from KRW controls and journals."""

import re
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from backend.app.discord_commands import read_json
from backend.app.korean_manual_broker import ManualBroker, OrderUncertain
from backend.app.korean_manual_orders import ManualOrders
from backend.app.korean_order_preview import money
from backend.app.korean_research import KST, instant, safe_text
from backend.app.order_quotes import read_fresh_quotes
from backend.app.us_sources import SYMBOL

NY = ZoneInfo('America/New_York')


def validate_input(code, quantity, limit):
    code = code.strip().upper() if isinstance(code, str) else ''
    if not SYMBOL.fullmatch(code) or type(quantity) is not int or not 1 <= quantity <= 20:
        raise ValueError('INVALID_ORDER_INPUT')
    price = money(limit)
    tick = Decimal('.01') if price >= 1 else Decimal('.0001')
    if price % tick:
        raise ValueError('INVALID_TICK_SIZE')
    return code, quantity, format(price.normalize(), 'f')


def load_controls(directory):
    path = directory / 'manual-live.json'
    if not path.exists():
        raise ValueError('MANUAL_LIVE_DISABLED')
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_MANUAL_CONTROLS_REQUIRED')
    data = read_json(path, 16000)
    if (data.get('mode') != 'HUMAN_CONFIRMED_US_LIMIT_BUY' or type(data.get('enabled')) is not bool
            or not re.fullmatch(r'[a-f0-9]{64}', str(data.get('account_fingerprint', '')))):
        raise ValueError('MANUAL_CONTROLS_INVALID')
    if (type(data.get('max_order_usd')) is not int or not 1 <= data['max_order_usd'] <= 500
            or type(data.get('max_daily_usd')) is not int
            or not data['max_order_usd'] <= data['max_daily_usd'] <= 1000):
        raise ValueError('MANUAL_LIMITS_INVALID')
    return data


async def snapshot_from_client(client, code):
    stocks = await client.get('stocks', {'symbols': code})
    if len(stocks) != 1 or stocks[0].get('symbol') != code:
        raise ValueError('STOCK_NOT_FOUND')
    calendar = await client.get('market-calendar/US', {'date': datetime.now(NY).date().isoformat()})
    warnings = await client.get(f'stocks/{code}/warnings')
    commissions = await client.get('commissions', account=True)
    quotes = await read_fresh_quotes(client, code)
    return dict(stock=stocks[0], calendar=calendar, warnings=warnings, commissions=commissions,
                **quotes)


def preview(snapshot, code, quantity, limit, *, now, max_amount=500):
    code, quantity, limit = validate_input(code, quantity, limit)
    s = snapshot['stock']
    if (s.get('symbol') != code or s.get('market') not in ('NASDAQ', 'NYSE', 'AMEX')
            or s.get('currency') != 'USD' or s.get('status') != 'ACTIVE'
            or s.get('securityType') != 'STOCK' or s.get('isCommonShare') is not True):
        raise ValueError('UNSUPPORTED_STOCK')
    today = now.astimezone(NY).date().isoformat()
    kst_day = now.astimezone(KST).date().isoformat()
    day = snapshot['calendar']['today']
    if day['date'] != today:
        raise ValueError('CALENDAR_STALE')
    if len(snapshot['prices']) != 1 or snapshot['prices'][0].get('symbol') != code:
        raise ValueError('QUOTE_MISMATCH')
    price, book, cash = snapshot['prices'][0], snapshot['book'], snapshot['cash']
    if any(v.get('currency') != 'USD' for v in (price, book, cash)):
        raise ValueError('CURRENCY_MISMATCH')
    blockers = []
    for label, at in (('시세', price['timestamp']), ('호가', book['timestamp']), ('달러 잔고', snapshot['cash_at'])):
        age = (now - instant(at)).total_seconds()
        if not 0 <= age <= 30:
            stamp = instant(at).strftime('%m/%d %H:%M:%S KST')
            action = '자동 재조회 후에도' if snapshot.get('quote_reads', 1) > 1 else '자동 조회 후'
            reason = '제공값 갱신 지연' if age > 30 else '제공 시각 불일치 · 갱신 확인 필요'
            blockers.append(f'{label} {action} {reason} · 마지막 제공 {stamp}')
    session = day.get('regularMarket')
    closes = session['endTime'] if session else None
    if not session or not instant(session['startTime']) <= now < instant(closes):
        blockers.append('미국 정규장 시간 외 · 장이 열린 뒤 다시 검토해주세요')
    for warning in snapshot['warnings']:
        # The endpoint returns active warnings; do not infer safety from a different time zone.
        blockers.append('거래 유의사항: ' + safe_text(warning.get('warningType', '확인 필요'), 50))
    rates = [money(c['commissionRate'], zero=True) for c in snapshot['commissions']
             if c.get('marketCountry') == 'US' and (not c.get('startDate') or c['startDate'] <= kst_day)
             and (not c.get('endDate') or c['endDate'] >= kst_day)]
    if not rates or max(rates) > Decimal('.1'):
        raise ValueError('COMMISSION_UNAVAILABLE')
    amount = money(limit) * quantity
    fee = (amount * max(rates)).quantize(Decimal('.01'), rounding=ROUND_CEILING)
    required, available_cash = amount + fee, money(cash['cashBuyingPower'], zero=True)
    if required > money(max_amount):
        blockers.append(f'실주문 1회 한도 ${max_amount:,} 초과 (예상 수수료 포함)')
    if required > available_cash:
        blockers.append('달러 현금 주문 가능 금액 부족 · 자동 환전하지 않음')
    asks = [(money(a['price']), money(a['volume'], zero=True)) for a in book['asks']
            if money(a['volume'], zero=True) > 0]
    bids = [money(b['price']) for b in book['bids'] if money(b['volume'], zero=True) > 0]
    ask, available = min(asks) if asks else (None, Decimal(0))
    if ask is None or not bids or max(bids) >= ask:
        blockers.append('정상 호가 확인 필요')
    return dict(code=code, name=safe_text(s['name'], 80), quantity=quantity, limit=limit,
                price=str(money(price['lastPrice'])), quote_at=price['timestamp'], book_at=book['timestamp'],
                cash_at=snapshot['cash_at'], cash=str(available_cash), amount=str(amount), fee=str(fee),
                required=str(required), ask=str(ask) if ask else None, ask_quantity=int(available),
                session_end=closes, checked_at=now.isoformat(), blockers=blockers,
                currency='USD', mode='HUMAN_CONFIRMED_US_LIMIT_BUY', executable=False,
                quote_reads=snapshot.get('quote_reads', 1), quote_requested_at=snapshot.get('quote_requested_at'))


class USManualBroker(ManualBroker):
    async def snapshot(self, code):
        return await snapshot_from_client(self.client, code)

    async def submit(self, payload, *, before_send=None):
        if self.controls.get('enabled') is not True:
            raise ValueError('MANUAL_LIVE_DISABLED')
        code, qty, price = validate_input(payload['symbol'], int(payload['quantity']), payload['price'])
        expected = dict(clientOrderId=payload.get('clientOrderId'), symbol=code, side='BUY',
                        orderType='LIMIT', timeInForce='DAY', quantity=str(qty), price=price)
        if (payload != expected or not re.fullmatch(r'manual-[a-f0-9]{24}', str(expected['clientOrderId']))
                or money(price) * qty > self.controls['max_order_usd']):
            raise ValueError('MANUAL_ORDER_PAYLOAD_INVALID')
        result = await self._once('orders', expected, before_send=before_send)
        if result.get('clientOrderId') != expected['clientOrderId']:
            raise OrderUncertain('ORDER_REFERENCE_MISMATCH')
        return result


class USManualOrders(ManualOrders):
    currency = 'USD'
    daily_limit_key = 'max_daily_usd'

    def __init__(self, config, directory, *, broker_factory=USManualBroker, clock=lambda: datetime.now(KST)):
        self.report_directory = directory
        # Missing US configuration must never fall back to the domestic channel.
        scoped = {**config, 'channel_id': config.get('us_channel_id', 'UNCONFIGURED')}
        super().__init__(scoped, directory / 'us-orders', broker_factory=broker_factory, clock=clock)

    def load_controls(self):
        return load_controls(self.directory)

    def validate_input(self, code, quantity, limit):
        return validate_input(code, quantity, limit)

    def research(self, code, now):
        path = self.report_directory / 'us-briefing.json'
        if not path.exists():
            return None
        report = read_json(path)
        if (report.get('report_type') != 'US_RESEARCH_V1'
                or report.get('date') != now.astimezone(NY).date().isoformat()
                or instant(report['generated_at']) > now):
            return None
        return next((r for r in report['stocks'] if r['symbol'] == code), None)

    async def checked(self, broker, row, controls):
        snapshot = await broker.snapshot(row['code'])
        now = self.clock()
        result = preview(snapshot, row['code'], row['quantity'], row['limit'], now=now,
                         max_amount=controls['max_order_usd'])
        research = self.research(row['code'], now)
        plan = research['plan'] if research else None
        result['entry_plan'] = {'plan': plan, 'action': research['action']} if research else None
        # Research is advisory; owner-confirmed prices are not gated by the strategy.
        return result

    def guidance(self, code, now, limit):
        row = self.research(code, now)
        if not row:
            return '이 종목의 당일 브리핑 분석이 없습니다. 직접 선택한 지정가 검토이며 매수 추천을 뜻하지 않습니다.'
        plan = row['plan']
        lines = ['분석 참고 · 직접 지정한 주문을 차단하지 않음', '브리핑 판단: ' + safe_text(row['action'], 30), safe_text(plan['reason'], 180)]
        if 'entry_low' in plan:
            lines.append(f"진입 검토 ${plan['entry_low']:,.2f}~${plan['entry_high']:,.2f}")
        return '\n'.join(lines)

    def render(self, row):
        result = super().render(row)
        return result + '\n-# USD 달러 기준 · 보유 달러만 사용 · 정규장 지정가 · 자동 환전 없음'
