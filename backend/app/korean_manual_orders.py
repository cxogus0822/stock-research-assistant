"""Owner-only human confirmations, durable no-retry journal, broker-reported fills."""

import fcntl
import os
import re
import uuid
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal

from backend.app import order_reservations as reservations
from backend.app.discord_commands import SNOWFLAKE, authorized, read_json, write_private_json
from backend.app.korean_manual_broker import DispatchRejected, ManualBroker, OrderRejected, order_id
from backend.app.korean_order_preview import money, preview, validate_input
from backend.app.korean_research import KST, instant, safe_text
from backend.app.manual_dispatch_guard import ManualLedgerChanged, build_dispatch_guard
from backend.app.order_guidance import price_guidance, research_row

UNCERTAIN = {'SUBMITTING', 'UNKNOWN', 'CANCEL_SUBMITTING', 'CANCEL_UNKNOWN'}
TERMINAL = {'FILLED', 'CANCELED', 'REJECTED', 'REPLACED'}
OPEN = {'PENDING', 'PARTIAL_FILLED'}
LABELS = {'RESERVATION_PREVIEW':'장 시작 예약 확인 대기', 'RESERVED':'봇에 예약 저장 · 증권사 접수 전', 'PREVIEW':'실제 매수 확인 대기', 'BLOCKED':'주문 보류', 'EXPIRED':'확인 기한 만료',
          'SUBMITTING':'접수 여부 확인 필요', 'UNKNOWN':'접수 여부 불명 · 재전송 금지',
          'ACCEPTED':'증권사 접수 · 체결 확인 전', 'PENDING':'미체결', 'PARTIAL_FILLED':'부분 체결',
          'FILLED':'전량 체결', 'CANCELED':'잔량 취소 완료', 'REJECTED':'증권사 거절',
          'REPLACED':'다른 주문으로 정정됨 · 증권사 앱 확인', 'PENDING_CANCEL':'취소 처리 중',
          'PENDING_REPLACE':'정정 처리 중', 'CANCEL_SUBMITTING':'취소 접수 확인 필요',
          'CANCEL_UNKNOWN':'취소 접수 불명 · 재전송 금지', 'CANCEL_SENT':'취소 접수 · 완료 확인 전',
          'CANCEL_REJECTED':'취소 거절 · 원주문 상태 확인', 'BROKER_UNKNOWN':'알 수 없는 증권사 상태'}


def persist(path, data):
    write_private_json(path, data)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def load_controls(directory):
    path = directory / 'manual-live.json'
    if not path.exists():
        raise ValueError('MANUAL_LIVE_DISABLED')
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_MANUAL_CONTROLS_REQUIRED')
    data = read_json(path, 16000)
    if (data.get('mode') != 'HUMAN_CONFIRMED_LIMIT_BUY' or type(data.get('enabled')) is not bool
            or not re.fullmatch(r'[a-f0-9]{64}', str(data.get('account_fingerprint','')))):
        raise ValueError('MANUAL_CONTROLS_INVALID')
    if (type(data.get('max_order_krw')) is not int or not 1 <= data['max_order_krw'] <= 1_000_000
            or type(data.get('max_daily_krw')) is not int
            or not data['max_order_krw'] <= data['max_daily_krw'] <= 2_000_000):
        raise ValueError('MANUAL_LIMITS_INVALID')
    return data


def render(row, *, currency="KRW"):
    def cash(value):
        number = money(value, zero=True)
        return (f"${number:,.4f}" if number % Decimal(".01") else f"${number:,.2f}") if currency == "USD" else f"{number:,.0f}원"
    label = LABELS.get(row['status'], '상태 확인 필요')
    if row['status'] == 'REJECTED' and row.get('rejection_stage') == 'PRE_DISPATCH':
        label = '전송 전 보류 · 주문 전송 없음'
    elif row['status'] == 'CANCEL_REJECTED' and row.get('cancel_rejection_stage') == 'PRE_DISPATCH':
        label = '취소 전 확인 조건 변경 · 취소 요청 전송 없음'
    lines = [f"## 실주문 · {row['name']} `{row['code']}`", '**실제 계좌의 돈으로 매수하는 화면입니다.**',
             f"- 상태: **{label}**",
             f"- **{row['quantity']}주 × 지정가 {cash(row['limit'])}**",
             f"- 주문금액 {cash(row['amount'])} · 예상 수수료 {cash(row['fee'])}",
             f"- 예상 필요금액 **{cash(row['required'])}** · 등록된 토스 계좌",
             f"- 증권사 확인 체결: **{row.get('filled',0)}/{row['quantity']}주**"]
    if row.get('average_filled_price'):
        lines.append(f"- 평균 체결가: {cash(row['average_filled_price'])}")
    if row.get('price_guidance'):
        lines += ['### 브리핑 가격 판단 · 참고용, 주문 차단 조건 아님', row['price_guidance']]
    if row.get('blockers'):
        lines += ['### 보류 이유', *['- '+safe_text(b,180) for b in row['blockers'][:5]]]
    if row.get('execution_mode') == 'OPEN':
        window = row['reservation']
        start = instant(window['open_at']).strftime('%m/%d %H:%M KST')
        end = instant(window['deadline']).strftime('%H:%M KST')
        lines += [f"- **예약 접수: {start}부터 {end}까지** · 지정한 가격·수량 유지",
                  '- 봇이 켜져 있어야 실행됩니다. 최신 시세·잔고 조건이 안 되면 기한 내 재확인 후 만료됩니다.']
        if money(row.get('cash', '0'), zero=True) < money(row['required']):
            lines.append('- 현재 현금 부족 · 접수 기한 내 잔고가 충족되어야 주문합니다. 자동 환전은 하지 않습니다.')
    if row['status']=='RESERVATION_PREVIEW':
        lines += [f"**{instant(row['expires_at']).strftime('%H:%M:%S')}까지 예약 조건에 동의할 때만:**",
                  f"`/실주문확인 확인번호:{row['id']} 확인문구:예약매수`"]
    if row['status']=='PREVIEW':
        lines += [f"**{instant(row['expires_at']).astimezone(KST).strftime('%H:%M:%S')}까지, 위 조건에 동의할 때만:**",
                  f"`/실주문확인 확인번호:{row['id']} 확인문구:실제매수`"]
    if row['status'] in UNCERTAIN or row['status']=='BROKER_UNKNOWN':
        lines.append('**실패로 단정할 수 없습니다. 토스 주문 내역을 확인하세요. 동일 주문을 다시 만들거나 재전송하지 않습니다.**')
    lines += [f"`/주문조회 확인번호:{row['id']}`", f"`/실주문취소 확인번호:{row['id']} 확인문구:잔량취소`",
              '-# 접수와 체결은 다릅니다. 취소 요청 중에도 체결될 수 있고 이미 체결된 수량은 취소되지 않습니다.']
    return '\n'.join(lines)


def matches(order, row, *, currency="KRW"):
    try:
        elapsed=(instant(order['orderedAt'])-instant(row['submitted_at'])).total_seconds()
        return (order.get('symbol')==row['code'] and order.get('side')=='BUY'
                and order.get('orderType')=='LIMIT' and order.get('timeInForce')=='DAY'
                and order.get('currency')==currency and money(order['quantity'])==row['quantity']
                and money(order['price'])==money(row['limit']) and -10<=elapsed<=120)
    except (KeyError,TypeError,ValueError):
        return False


class ManualOrders:
    currency = 'KRW'
    daily_limit_key = 'max_daily_krw'

    def load_controls(self):
        return load_controls(self.directory)

    def validate_input(self, code, quantity, limit):
        return validate_input(code, quantity, limit)

    def render(self, row):
        return render(row, currency=self.currency)

    def matches(self, order, row):
        return matches(order, row, currency=self.currency)

    def guidance(self, code, now, limit):
        return price_guidance(self.directory, code, now=now, reference=limit)

    def __init__(self, config, directory, *, broker_factory=ManualBroker, clock=lambda:datetime.now(KST)):
        self.config,self.directory,self.factory,self.clock=config,directory,broker_factory,clock

    def authorize(self, context):
        if not authorized(self.config,context) or not SNOWFLAKE.fullmatch(str(context.get('interaction_id',''))):
            raise ValueError('UNAUTHORIZED_ORDER_CONTEXT')

    @contextmanager
    def ledger(self):
        self.directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        with (self.directory/'manual-orders.lock').open('a') as lock:
            try:
                fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('ORDER_REVIEW_BUSY') from None
            path=self.directory/'manual-orders.json'
            existed = path.exists()
            if path.is_symlink():
                raise ManualLedgerChanged('MANUAL_LEDGER_CHANGED')
            data=read_json(path,10_000_000) if existed else {'mode':'HUMAN_CONFIRMED_LIVE','orders':{}}
            if data.get('mode')!='HUMAN_CONFIRMED_LIVE':
                raise ValueError('MANUAL_LEDGER_INVALID')
            expected = deepcopy(data) if existed else None

            def save():
                nonlocal existed, expected
                # The cooperative flock serializes service writers. Detect an
                # external replacement across awaits without restoring old data.
                try:
                    unchanged = (not path.is_symlink() and path.exists() == existed
                                 and (not existed or read_json(path,10_000_000) == expected))
                except Exception:
                    unchanged = False
                if not unchanged:
                    raise ManualLedgerChanged('MANUAL_LEDGER_CHANGED')
                persist(path,data)
                existed, expected = True, deepcopy(data)

            # Save every external side-effect intent explicitly before awaiting it.
            yield data,save

    def controls(self, expected=None, *, require_enabled=True):
        data=self.load_controls()
        if expected is not None and data!=expected:
            raise ValueError('MANUAL_CONTROLS_CHANGED')
        if require_enabled and not data['enabled']:
            raise ValueError('MANUAL_LIVE_DISABLED')
        return data

    async def checked(self, broker, row, controls):
        snap=await broker.snapshot(row['code'])
        now=self.clock()
        result=preview(snap,row['code'],row['quantity'],row['limit'],now=now,max_amount=controls['max_order_krw'])
        result['blockers']=[b.replace('모의 검증 한도','실주문 한도') for b in result['blockers']]
        research=research_row(self.directory,row['code'],now)
        plan=research['entry_plan'] if research else None
        result['entry_plan']=plan
        return result

    async def refresh(self, broker, row):
        if not row.get('broker_id'):
            return
        order=await broker.lookup(row['broker_id'])
        if (order.get('orderId')!=row['broker_id'] or order.get('symbol')!=row['code']
                or order.get('side')!='BUY' or order.get('orderType')!='LIMIT'
                or order.get('currency')!=self.currency or order.get('timeInForce')!='DAY'
                or money(order['quantity'])!=row['quantity'] or money(order['price'])!=money(row['limit'])):
            raise ValueError('BROKER_ORDER_MISMATCH')
        filled=money(order['execution']['filledQuantity'],zero=True)
        if filled!=filled.to_integral_value() or not row.get('filled',0)<=filled<=row['quantity']:
            raise ValueError('BROKER_FILL_INVALID')
        average=order['execution'].get('averageFilledPrice')
        if filled and (average is None or money(average)>money(row['limit'])):
            raise ValueError('BROKER_FILL_INVALID')
        status=order['status']
        if status=='FILLED' and filled!=row['quantity']:
            raise ValueError('BROKER_FILL_INVALID')
        row.update(filled=int(filled),average_filled_price=average,broker_status=status,
                   last_checked_at=self.clock().isoformat())
        if status in TERMINAL:
            row['status']=status
        elif row['status'] in {'CANCEL_SUBMITTING','CANCEL_UNKNOWN','CANCEL_SENT'}:
            if row.get('cancel_id'):
                cancellation=await broker.lookup(row['cancel_id'])
                if cancellation.get('orderId')!=row['cancel_id']:
                    raise ValueError('BROKER_ORDER_MISMATCH')
                row['cancel_broker_status']=cancellation.get('status')
                if cancellation.get('status')=='CANCEL_REJECTED':
                    row['status']='CANCEL_REJECTED'
        else:
            row['status']=status if status in OPEN|{'PENDING_CANCEL','PENDING_REPLACE'} else 'BROKER_UNKNOWN'

    async def submit_once(self, broker, row, context, controls, save, *, ledger, orders, checked):
        self.controls(controls)
        row.update(status='SUBMITTING', submitted_at=self.clock().isoformat(),
                   confirm_interaction=str(context['interaction_id']))
        save()
        payload={'clientOrderId':row['client_id'],'symbol':row['code'],'side':'BUY',
                 'orderType':'LIMIT','timeInForce':'DAY','quantity':str(row['quantity']),'price':row['limit']}
        gate = (build_dispatch_guard(self, orders, row, context, controls, ledger=ledger,
                                     action='submit', checked=checked, payload=payload)
                if getattr(broker, 'supports_dispatch_guard', False) is True else None)
        try:
            result = (await broker.submit(payload, before_send=gate) if gate is not None
                      else await broker.submit(payload))
            accepted_id = order_id(result['orderId'])
        except OrderRejected as error:
            if gate is not None:
                gate.check_ledger_unchanged()
            row['status']='REJECTED'
            row['rejection_stage'] = 'PRE_DISPATCH' if isinstance(error, DispatchRejected) else 'BROKER'
            save()
        except BaseException:
            if gate is not None:
                gate.check_ledger_unchanged()
            row['status']='UNKNOWN'
            save()
            raise
        else:
            # Persistence is outside the dispatch exception handlers: a changed
            # journal must never be overwritten with this stale in-memory row.
            if gate is not None:
                gate.check_ledger_unchanged()
            row.update(broker_id=accepted_id,status='ACCEPTED')
            save()

    async def process_reservations(self):
        await reservations.process(self)

    async def handle(self, command, context, *, code=None,quantity=None,limit=None,review_id=None,confirmation=None,broker_id=None,reserve=False):
        self.authorize(context)
        if (reserve is not None and type(reserve) is not bool) or (reserve and command != '매수검토'):
            raise ValueError('INVALID_ORDER_INPUT')
        if command=='실주문중지':
            with self.ledger() as (ledger,save):
                controls=self.controls(require_enabled=False)
                controls['enabled']=False
                persist(self.directory/'manual-live.json',controls)
                for row in ledger['orders'].values():
                    if row['status'] in reservations.PENDING:
                        row.update(status='CANCELED', blockers=['실주문 중지로 예약 취소'])
                save()
            return {'status':'DISABLED','content':'새 실주문을 중지하고 접수 전 예약을 취소했습니다. 이미 접수된 주문은 자동 취소되지 않습니다. 실주문 조회·잔량 취소는 계속 가능합니다.'}
        controls=self.controls(require_enabled=command in ('매수검토','실주문확인'))
        with self.ledger() as (ledger,save):
            orders=ledger['orders']
            if command=='매수검토':
                code,quantity,limit=self.validate_input(code,quantity,limit)
                duplicate=next((o for o in orders.values() if o['request_id']==str(context['interaction_id'])),None)
                if duplicate:
                    if ((duplicate['code'],duplicate['quantity'],duplicate['limit'],duplicate['owner'])!=(code,quantity,limit,str(context['user_id']))
                            or (reserve is not None and (duplicate.get('execution_mode')=='OPEN') != reserve)):
                        raise ValueError('DUPLICATE_REQUEST_CONFLICT')
                    return {'status':duplicate['status'],'content':self.render(duplicate)}
                seed={'code':code,'quantity':quantity,'limit':limit}
                async with self.factory(controls) as broker:
                    if reserve is None:
                        snapshot=await broker.reservation_snapshot(code,self.currency)
                        reserve=not reservations.regular_open(snapshot,self.currency,self.clock())
                        checked=(await reservations.review(self,broker,seed,controls,snapshot=snapshot)
                                 if reserve else await self.checked(broker,seed,controls))
                    else:
                        checked=await reservations.review(self,broker,seed,controls) if reserve else await self.checked(broker,seed,controls)
                self.controls(controls)
                now=self.clock()
                row={**checked,'id':uuid.uuid4().hex[:16],'client_id':'manual-'+uuid.uuid4().hex[:24],
                     'owner':str(context['user_id']),'request_id':str(context['interaction_id']),
                     'account_fingerprint':controls['account_fingerprint'], 'created_at':now.isoformat(),
                     'expires_at':(now+timedelta(seconds=120)).isoformat(),'filled':0,
                     'status':'BLOCKED' if checked['blockers'] else ('RESERVATION_PREVIEW' if reserve else 'PREVIEW'),
                     'price_guidance':self.guidance(code,now,limit)}
                orders[row['id']]=row
                save()
            else:
                if not isinstance(review_id,str) or not re.fullmatch(r'[a-f0-9]{16}',review_id):
                    raise ValueError('INVALID_REVIEW_ID')
                row=orders.get(review_id)
                if not row or row['owner']!=str(context['user_id']):
                    raise ValueError('REVIEW_NOT_FOUND')
                if row['account_fingerprint']!=controls['account_fingerprint']:
                    raise ValueError('MANUAL_ACCOUNT_CONFIGURATION_CHANGED')
                if row['status'] in {'PREVIEW','RESERVATION_PREVIEW'} and self.clock()>=instant(row['expires_at']):
                    row['status']='EXPIRED'
                    save()
                if command=='실주문확인' and row.get('execution_mode')=='OPEN':
                    await reservations.confirm(self,row,context,confirmation,controls,orders,save)
                    return {'status':row['status'],'content':self.render(row)}
                if command=='주문조회' and not row.get('broker_id') and row['status'] not in UNCERTAIN:
                    if row['status']=='RESERVED' and self.clock()>=instant(row['reservation']['deadline']):
                        row.update(status='EXPIRED',blockers=['예약 접수 기한 만료'])
                        save()
                    return {'status':row['status'],'content':self.render(row)}
                if command=='실주문확인':
                    if confirmation!='실제매수':
                        raise ValueError('EXPLICIT_LIVE_CONFIRMATION_REQUIRED')
                    if row['status']=='PREVIEW':
                        if any(o['status'] in UNCERTAIN|{'BROKER_UNKNOWN'} for o in orders.values()):
                            raise ValueError('UNRESOLVED_LIVE_ORDER')
                        async with self.factory(controls) as broker:
                            checked=await self.checked(broker,row,controls)
                            now=self.clock()
                            if now>=instant(row['expires_at']):
                                row['status']='EXPIRED'
                                save()
                                return {'status':row['status'],'content':self.render(row)}
                            if money(checked['required'])>money(row['required']):
                                checked['blockers'].append('예상 필요금액 증가 · 새 검토 필요')
                            used=reservations.daily_used(orders,now,exclude=row['id'])
                            if used+money(checked['required'])>controls[self.daily_limit_key]:
                                checked['blockers'].append('실주문 하루 한도 초과')
                            row['blockers']=checked['blockers']
                            if row['blockers']:
                                row['status']='BLOCKED'
                                save()
                            else:
                                await self.submit_once(broker,row,context,controls,save, ledger=ledger, orders=orders, checked=checked)
                elif command=='주문조회':
                    async with self.factory(controls) as broker:
                        if row['status'] in {'SUBMITTING','UNKNOWN'} and not row.get('broker_id'):
                            candidates=[o for o in await broker.candidates(row) if self.matches(o,row)]
                            choices='\n'.join(f"- `{order_id(o['orderId'])}` · {safe_text(o['status'],30)}" for o in candidates[:5])
                            return {'status':row['status'],'content':
                                    '## 실주문 접수 확인 필요\n같은 조건·접수 시각의 주문 후보입니다. 자동으로 같은 주문이라고 판단하지 않습니다.\n'
                                    + (choices or '일치 후보를 찾지 못했습니다. 미접수를 확정한 것은 아닙니다. 토스에서 확인해주세요.')
                                    + '\n본인의 해당 주문임을 확인한 경우에만 '
                                    + f'`/실주문연결 확인번호:{row["id"]} 증권사주문번호:후보ID 확인문구:동일주문`\n'
                                    + '주문을 다시 전송하지 않습니다. 불명확한 주문을 해결하기 전 새 실주문은 차단됩니다.'}
                        await self.refresh(broker,row)
                    save()
                elif command=='실주문연결':
                    if confirmation!='동일주문' or row['status'] not in {'SUBMITTING','UNKNOWN'} or row.get('broker_id'):
                        raise ValueError('ORDER_LINK_NOT_ALLOWED')
                    broker_id=order_id(broker_id)
                    if any(o.get('broker_id')==broker_id for o in orders.values()):
                        raise ValueError('BROKER_ORDER_ALREADY_LINKED')
                    async with self.factory(controls) as broker:
                        order=await broker.lookup(broker_id)
                        if not self.matches(order,row):
                            raise ValueError('BROKER_ORDER_MISMATCH')
                        candidate={**row,'broker_id':broker_id,'status':'ACCEPTED'}
                        await self.refresh(broker,candidate)
                        candidate['linked_by_interaction']=str(context['interaction_id'])
                        row.update(candidate)
                        save()
                elif command=='실주문취소':
                    if confirmation!='잔량취소':
                        raise ValueError('EXPLICIT_CANCEL_CONFIRMATION_REQUIRED')
                    if str(context['interaction_id']) in row.get('cancel_interactions',[]):
                        return {'status':row['status'],'content':self.render(row)}
                    if row['status'] in {'PREVIEW','RESERVATION_PREVIEW','RESERVED'}:
                        row['status']='CANCELED'
                        save()
                    elif row.get('broker_id') and row['status'] not in TERMINAL:
                        async with self.factory(controls) as broker:
                            await self.refresh(broker,row)
                            save()
                            if row['status'] in OPEN|{'CANCEL_REJECTED'}:
                                self.controls(controls,require_enabled=False)
                                row['status']='CANCEL_SUBMITTING'
                                row.setdefault('cancel_interactions',[]).append(str(context['interaction_id']))
                                save()
                                gate = (build_dispatch_guard(self, orders, row, context, controls,
                                                             ledger=ledger, action='cancel', broker_id=row['broker_id'])
                                        if getattr(broker, 'supports_dispatch_guard', False) is True else None)
                                try:
                                    result = (await broker.cancel(row['broker_id'], before_send=gate)
                                              if gate is not None else await broker.cancel(row['broker_id']))
                                    accepted_id = order_id(result['orderId'])
                                except OrderRejected as error:
                                    if gate is not None:
                                        gate.check_ledger_unchanged()
                                    row['status']='CANCEL_REJECTED'
                                    row['cancel_rejection_stage'] = ('PRE_DISPATCH' if isinstance(error, DispatchRejected)
                                                                     else 'BROKER')
                                    save()
                                except BaseException:
                                    if gate is not None:
                                        gate.check_ledger_unchanged()
                                    row['status']='CANCEL_UNKNOWN'
                                    save()
                                    raise
                                else:
                                    if gate is not None:
                                        gate.check_ledger_unchanged()
                                    row.update(cancel_id=accepted_id,status='CANCEL_SENT')
                                    save()
                else:
                    raise ValueError('UNKNOWN_ORDER_COMMAND')
            return {'status':row['status'],'content':self.render(row)}
