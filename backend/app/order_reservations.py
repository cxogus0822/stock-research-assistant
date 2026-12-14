"""Durable next-open orders, submitted only after explicit owner confirmation."""

from datetime import timedelta
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from backend.app.korean_order_preview import money
from backend.app.korean_research import KST, instant, safe_text

PENDING = {'RESERVATION_PREVIEW', 'RESERVED'}


def regular_open(snapshot, currency, now):
    zone = ZoneInfo('America/New_York') if currency == 'USD' else KST
    day = snapshot['calendar']['today']
    if day['date'] != now.astimezone(zone).date().isoformat():
        raise ValueError('CALENDAR_STALE')
    session = day.get('regularMarket') if currency == 'USD' else (day.get('integrated') or {}).get('regularMarket')
    if not session:
        return False
    opening = instant(session['startTime'])
    closing = instant((session.get('singlePriceAuctionStartTime') if currency == 'KRW' else None) or session['endTime'])
    if opening.astimezone(zone).date().isoformat() != day['date'] or not opening < closing <= opening + timedelta(hours=24):
        raise ValueError('RESERVATION_CALENDAR_INVALID')
    return opening <= now < closing


def next_open(snapshot, currency, now):
    zone = ZoneInfo('America/New_York') if currency == 'USD' else KST
    today = now.astimezone(zone).date().isoformat()
    cal = snapshot['calendar']
    if cal['today']['date'] != today:
        raise ValueError('CALENDAR_STALE')
    for key in ('today', 'nextBusinessDay'):
        day = cal.get(key) or {}
        regular = day.get('regularMarket') if currency == 'USD' else (day.get('integrated') or {}).get('regularMarket')
        if not regular:
            continue
        opening = instant(regular['startTime'])
        closing = instant((regular.get('singlePriceAuctionStartTime') if currency == 'KRW' else None) or regular['endTime'])
        if opening.astimezone(zone).date().isoformat() != day['date'] or not opening < closing <= opening + timedelta(hours=24):
            raise ValueError('RESERVATION_CALENDAR_INVALID')
        if opening <= now:
            continue
        if opening > now + timedelta(days=10):
            raise ValueError('RESERVATION_CALENDAR_INVALID')
        return {'open_at': opening.isoformat(), 'deadline': min(opening+timedelta(minutes=15), closing).isoformat(),
                'session_end': closing.isoformat(), 'session_date': day['date']}
    raise ValueError('RESERVATION_SESSION_UNAVAILABLE')


async def review(service, broker, row, controls, *, snapshot=None):
    snap = snapshot if snapshot is not None else await broker.reservation_snapshot(row['code'], service.currency)
    now, currency = service.clock(), service.currency
    code, qty, limit = service.validate_input(row['code'], row['quantity'], row['limit'])
    stocks = snap['stocks']
    markets = ('NASDAQ','NYSE','AMEX') if currency == 'USD' else ('KOSPI','KOSDAQ')
    if (len(stocks) != 1 or stocks[0].get('symbol') != code or stocks[0].get('currency') != currency
            or stocks[0].get('market') not in markets or stocks[0].get('status') != 'ACTIVE'
            or stocks[0].get('securityType') != 'STOCK' or stocks[0].get('isCommonShare') is not True):
        raise ValueError('UNSUPPORTED_STOCK')
    window = next_open(snap, currency, now)
    country = 'US' if currency == 'USD' else 'KR'
    today = now.astimezone(KST).date().isoformat()
    rates = [money(c['commissionRate'], zero=True) for c in snap['commissions']
             if c.get('marketCountry') == country and (not c.get('startDate') or c['startDate'] <= today)
             and (not c.get('endDate') or c['endDate'] >= today)]
    if not rates or max(rates) > Decimal('.1'):
        raise ValueError('COMMISSION_UNAVAILABLE')
    amount = money(limit)*qty
    fee = (amount*max(rates)).quantize(Decimal('.01' if currency == 'USD' else '1'), rounding=ROUND_CEILING)
    if snap['cash'].get('currency') != currency:
        raise ValueError('CURRENCY_MISMATCH')
    cash, required = money(snap['cash']['cashBuyingPower'], zero=True), amount+fee
    blockers = []
    if required > controls['max_order_usd' if currency == 'USD' else 'max_order_krw']:
        blockers.append('실주문 1회 한도 초과 (예상 수수료 포함)')
    for warning in snap['warnings']:
        blockers.append('거래 유의사항: '+safe_text(warning.get('warningType','확인 필요'),50))
    if currency == 'KRW':
        detail = stocks[0].get('koreanMarketDetail') or {}
        if detail.get('liquidationTrading') is not False or detail.get('krxTradingSuspended') is not False:
            blockers.append('정리매매·거래정지 또는 상태 미확인')
        if detail.get('nxtSupported') and detail.get('nxtTradingSuspended') is not False:
            blockers.append('대체거래소 거래정지 또는 상태 미확인')
    return dict(code=code, name=safe_text(stocks[0]['name'],80), quantity=qty, limit=limit,
                amount=str(amount), fee=str(fee), required=str(required), cash=str(cash), currency=currency,
                checked_at=now.isoformat(), blockers=blockers, execution_mode='OPEN', reservation=window,
                entry_plan=None, executable=False)


def daily_used(orders, now, *, exclude=None):
    day = now.astimezone(KST).date()
    used = Decimal(0)
    for row in orders.values():
        if row.get('id') == exclude:
            continue
        if row.get('submitted_at'):
            if instant(row['submitted_at']).date() == day:
                used += money(row['required'])
        elif row['status'] == 'RESERVED' and instant(row['reservation']['open_at']).date() == day:
            used += money(row['required'])
    return used


async def confirm(service, row, context, confirmation, controls, orders, save):
    if confirmation != '예약매수':
        raise ValueError('EXPLICIT_RESERVATION_CONFIRMATION_REQUIRED')
    if row['status'] != 'RESERVATION_PREVIEW':
        return
    from backend.app.korean_manual_orders import UNCERTAIN
    if any(o['status'] in UNCERTAIN | {'BROKER_UNKNOWN'} for o in orders.values()):
        raise ValueError('UNRESOLVED_LIVE_ORDER')
    async with service.factory(controls) as broker:
        checked = await review(service, broker, row, controls)
    now = service.clock()
    if now >= instant(row['expires_at']) or now >= instant(row['reservation']['open_at']):
        row['status'] = 'EXPIRED'
        save()
        return
    if checked['reservation'] != row['reservation']:
        checked['blockers'].append('예약 장 시작 시각 변경 · 새 검토 필요')
    if money(checked['required']) > money(row['required']):
        checked['blockers'].append('예상 필요금액 증가 · 새 검토 필요')
    used = daily_used(orders, instant(row['reservation']['open_at']), exclude=row['id'])
    if used + money(checked['required']) > controls[service.daily_limit_key]:
        checked['blockers'].append('예약과 접수 주문을 포함한 하루 한도 초과')
    row['blockers'] = checked['blockers']
    row['cash'] = checked['cash']
    if row['blockers']:
        row['status'] = 'BLOCKED'
    else:
        service.controls(controls)
        row.update(status='RESERVED', reservation_confirmed_at=now.isoformat(),
                   reservation_context={k:str(context[k]) for k in ('application_id','guild_id','channel_id','user_id','interaction_id')})
    save()


async def process(service):
    """Called by the bot worker; the only authority is a durable user confirmation."""
    from backend.app.korean_manual_orders import UNCERTAIN
    from backend.app.manual_dispatch_guard import ManualLedgerChanged
    if not (service.directory/'manual-orders.json').exists():
        return
    with service.ledger() as (ledger, save):
        orders = ledger['orders']
        pending = sorted((r for r in orders.values() if r['status']=='RESERVED'),
                         key=lambda r:(r.get('last_checked_at',''),r['reservation']['open_at']))
        if not pending:
            return
        controls = service.controls(require_enabled=False)
        for row in pending:
            now = service.clock()
            if not controls['enabled']:
                row.update(status='CANCELED', blockers=['실주문 중지로 예약 취소'])
                save()
                continue
            context = row.get('reservation_context', {})
            try:
                service.authorize(context)
                if (row.get('execution_mode') != 'OPEN' or not row.get('reservation_confirmed_at')
                        or row['owner'] != context['user_id'] or row['account_fingerprint'] != controls['account_fingerprint']):
                    raise ValueError('RESERVATION_AUTHORITY_CHANGED')
            except (ValueError, KeyError):
                row.update(status='CANCELED', blockers=['예약 사용자·채널·계좌 확인 불일치 · 새 검토 필요'])
                save()
                continue
            opening, deadline = instant(row['reservation']['open_at']), instant(row['reservation']['deadline'])
            if now >= deadline:
                row.update(status='EXPIRED', blockers=['장 시작 후 15분 내 접수 조건 미충족 · 예약 만료'])
                save()
                continue
            if now < opening:
                continue
            if any(o['status'] in UNCERTAIN | {'BROKER_UNKNOWN'} for o in orders.values()):
                row.update(blockers=['접수 여부 불명 주문 해결 전 예약 접수 대기'], last_checked_at=now.isoformat())
                save()
                continue
            # Only GET work is retryable. Once submit starts the normal no-retry journal takes over.
            try:
                async with service.factory(controls) as broker:
                    checked = await service.checked(broker, row, controls)
                    now = service.clock()
                    if now >= deadline:
                        row.update(status='EXPIRED', blockers=['예약 접수 기한 만료'])
                        save()
                        continue
                    if checked.get('session_end') != row['reservation']['session_end']:
                        # Compare instants: broker formatting may change between reads.
                        if not checked.get('session_end') or instant(checked['session_end']) != instant(row['reservation']['session_end']):
                            row.update(status='BLOCKED', blockers=['예약 거래일·장 종료 시각 변경 · 새 검토 필요'])
                            save()
                            continue
                    if money(checked['required']) > money(row['required']):
                        row.update(status='BLOCKED', blockers=['예상 필요금액 증가 · 새 검토 필요'])
                        save()
                        continue
                    used = daily_used(orders, now, exclude=row['id'])
                    if used + money(checked['required']) > controls[service.daily_limit_key]:
                        checked['blockers'].append('예약과 접수 주문을 포함한 하루 한도 초과')
                    row.update(blockers=checked['blockers'], last_checked_at=now.isoformat())
                    save()
                    if row['blockers']:
                        continue
                    await service.submit_once(broker, row, context, controls, save, ledger=ledger, orders=orders, checked=checked)
            except ManualLedgerChanged:
                raise
            except Exception:
                if row['status'] == 'RESERVED':
                    row.update(blockers=['최신 시세·계좌 조회 실패 · 접수 기한 내 다시 확인'], last_checked_at=service.clock().isoformat())
                    save()
                # SUBMITTING/UNKNOWN never returns to RESERVED, including a lost response.
                if row['status'] in UNCERTAIN:
                    break
