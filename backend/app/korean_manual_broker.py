"""Explicit human-confirmed domestic limit orders. Never used by the strategy engine."""

import asyncio
import hashlib
import inspect
import re
import time
from copy import deepcopy
from urllib.parse import quote

from backend.app.broker_runtime import BrokerBusy, broker_session
from backend.app.config import Settings
from backend.app.korean_order_preview import snapshot_from_client, validate_input
from backend.app.toss import TossClient


class OrderUncertain(RuntimeError):
    pass


class OrderRejected(RuntimeError):
    pass


class DispatchRejected(OrderRejected):
    """The order request was refused locally before broker dispatch."""


def account_fingerprint(settings):
    if not settings.toss_account_seq:
        raise ValueError('ACCOUNT_SEQ_MISSING')
    return hashlib.sha256(settings.toss_account_seq.encode()).hexdigest()


def order_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', value):
        raise ValueError('INVALID_BROKER_ORDER_ID')
    return value


class ManualBroker:
    supports_dispatch_guard = True

    def __init__(self, controls, *, settings=None, client_factory=TossClient, runtime=None):
        self.controls = controls
        self.settings = settings or Settings()
        self.factory = client_factory
        self.client = None
        self.runtime = runtime
        self._session = None

    async def __aenter__(self):
        if (not self.settings.dry_run or self.settings.data_source != 'toss'
                or account_fingerprint(self.settings) != self.controls['account_fingerprint']):
            raise ValueError('MANUAL_ACCOUNT_CONFIGURATION_CHANGED')
        self._session = broker_session(self.settings, runtime=self.runtime,
                                       client_factory=self.factory, priority='foreground')
        try:
            self.client = await self._session.__aenter__()
        except BrokerBusy:
            raise ValueError('BROKER_BUSY') from None
        return self

    async def __aexit__(self, *exc):
        return await self._session.__aexit__(*exc)

    async def snapshot(self, code):
        return await snapshot_from_client(self.client, code)

    async def reservation_snapshot(self, code, currency):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        zone = ZoneInfo('America/New_York' if currency == 'USD' else 'Asia/Seoul')
        country = 'US' if currency == 'USD' else 'KR'
        return {
            'stocks': await self.client.get('stocks', {'symbols': code}),
            'calendar': await self.client.get('market-calendar/' + country, {'date': datetime.now(zone).date().isoformat()}),
            'commissions': await self.client.get('commissions', account=True),
            'cash': await self.client.get('buying-power', {'currency': currency}, account=True),
            'warnings': await self.client.get(f'stocks/{code}/warnings'),
        }

    async def lookup(self, broker_id):
        return await self.client.get('orders/' + quote(order_id(broker_id), safe=''), account=True)

    async def candidates(self, row):
        day=row['submitted_at'][:10]
        found=[]
        for status in ('OPEN','CLOSED'):
            cursor=None
            seen=set()
            for _ in range(20):
                params={'status':status,'symbol':row['code'],'from':day,'to':day,'limit':100}
                if cursor:
                    params['cursor']=cursor
                page=await self.client.get('orders',params,account=True)
                found.extend(page['orders'])
                if not page['hasNext']:
                    break
                cursor=page.get('nextCursor')
                if not cursor or cursor in seen:
                    raise ValueError('ORDER_HISTORY_INCOMPLETE')
                seen.add(cursor)
            else:
                raise ValueError('ORDER_HISTORY_INCOMPLETE')
        return found

    def _dispatch_guard(self, payload, before_send, *, required):
        if before_send is None and not required:
            return None
        if not callable(before_send):
            raise DispatchRejected('MANUAL_DISPATCH_GUARD_REQUIRED')
        client, settings, controls = self.client, self.settings, self.controls
        account = settings.toss_account_seq
        frozen_controls, frozen_payload = deepcopy(controls), deepcopy(payload)
        shared, http = getattr(client, '_coordinated_http', None), client.http

        def bindings_match():
            return (self.client is client and self.settings is settings and self.controls is controls
                    and getattr(client, '_coordinated_http', None) is shared and client.http is http
                    and isinstance(account, str) and bool(account)
                    and settings.toss_account_seq == account
                    and getattr(client, 'c', settings).toss_account_seq == account
                    and controls == frozen_controls and payload == frozen_payload)

        def check():
            try:
                if not bindings_match():
                    return False
                allowed = before_send()
                if inspect.isawaitable(allowed):
                    if inspect.iscoroutine(allowed):
                        allowed.close()
                    return False
                return allowed is True and bindings_match()
            except Exception:
                return False

        return check

    async def _shared_post(self, path, payload, gate):
        from backend.app.broker_coordination import CoordinationError

        shared, http = self.client._coordinated_http, self.client.http
        request = http.build_request('POST', '/api/v1/' + path, json=payload,
            headers={'X-Tossinvest-Account': self.settings.toss_account_seq},
            extensions={'broker_before_send': gate, 'broker_deadline': shared.deadline()})
        try:
            return await http.send(request)
        except CoordinationError as error:
            if not request.extensions.get('broker_dispatched'):
                raise DispatchRejected(str(error)) from None
            raise OrderUncertain('BROKER_RESPONSE_UNCERTAIN') from None

    async def _once(self, path, payload, *, before_send=None):
        shared = getattr(self.client, '_coordinated_http', None) is not None
        gate = self._dispatch_guard(payload, before_send, required=shared)
        if gate is not None and not gate():
            raise DispatchRejected('MANUAL_NOT_AUTHORIZED')
        # No retry, including 401/429/5xx. A dropped response can still mean accepted.
        try:
            if shared:
                response = await self._shared_post(path, payload, gate)
            else:
                headers = {'Authorization':'Bearer ' + await self.client.token(),
                           'X-Tossinvest-Account':self.settings.toss_account_seq}
                async with self.client._request_lock:
                    await asyncio.sleep(max(0, self.client._next-time.monotonic()))
                    if gate is not None and not gate():
                        raise DispatchRejected('MANUAL_NOT_AUTHORIZED')
                    response = await self.client.http.post('/api/v1/' + path, json=payload, headers=headers)
                    self.client._next=time.monotonic()+.4
            if response.status_code in (400, 401, 403, 422):
                raise OrderRejected('BROKER_REJECTED')
            if response.status_code != 200:
                raise OrderUncertain('BROKER_RESPONSE_UNCERTAIN')
            result = response.json()['result']
            order_id(result['orderId'])
            return result
        except OrderRejected:
            raise
        except Exception:
            raise OrderUncertain('BROKER_RESPONSE_UNCERTAIN') from None

    async def submit(self, payload, *, before_send=None):
        if self.controls.get('enabled') is not True:
            raise ValueError('MANUAL_LIVE_DISABLED')
        code, qty, price = validate_input(payload['symbol'], int(payload['quantity']), payload['price'])
        expected = {'clientOrderId':payload.get('clientOrderId'), 'symbol':code, 'side':'BUY',
                    'orderType':'LIMIT', 'timeInForce':'DAY', 'quantity':str(qty), 'price':price}
        if (payload != expected or not re.fullmatch(r'manual-[a-f0-9]{24}', str(expected['clientOrderId']))
                or int(price)*qty > self.controls['max_order_krw']):
            raise ValueError('MANUAL_ORDER_PAYLOAD_INVALID')
        result = await self._once('orders', expected, before_send=before_send)
        if result.get('clientOrderId') != expected['clientOrderId']:
            raise OrderUncertain('ORDER_REFERENCE_MISMATCH')
        return result

    async def cancel(self, broker_id, *, before_send=None):
        return await self._once('orders/' + quote(order_id(broker_id), safe='') + '/cancel', {},
                                before_send=before_send)
