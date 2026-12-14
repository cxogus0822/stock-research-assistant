"""Offline end-to-end service gates through real manual adapter dispatch methods."""

import asyncio
import json
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from backend.app.broker_coordination import CoordinationError
from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_manual_broker import ManualBroker, OrderUncertain
from backend.app.korean_research import instant
from backend.app.us_manual_orders import USManualBroker
from tests.test_coordinated_writes import client_factory as client_factory
from tests.test_order_reservations import reserve
from tests.test_order_reservations import setup as reservation_setup
from tests.test_us_manual_orders import review
from tests.test_us_manual_orders import setup as us_setup


def rows(service):
    return read_json(service.directory / 'manual-orders.json')['orders']


def mutate_durable(service, review_id, **changes):
    path = service.directory / 'manual-orders.json'
    ledger = read_json(path)
    ledger['orders'][review_id].update(changes)
    write_private_json(path, ledger)


class OfflineSharedHTTP:
    """No transport exists: model coordinator's initial/auth/wait/final boundaries."""

    def __init__(self, harness):
        self.harness = harness

    def build_request(self, method, path, **kwargs):
        return httpx.Request(method, 'https://broker.invalid' + path, **kwargs)

    async def send(self, request):
        harness = self.harness
        gate = request.extensions['broker_before_send']
        if gate() is not True:
            raise CoordinationError('PRE_DISPATCH_REJECTED')
        # The real service must have saved its intent before reaching OAuth.
        assert any(row['status'] in ('SUBMITTING', 'CANCEL_SUBMITTING')
                   for row in rows(harness.service).values())
        harness.auth_calls += 1
        for phase in ('auth', 'rate'):
            await asyncio.sleep(0)
            if harness.phase == phase and harness.change is not None:
                harness.change()
        if gate() is not True:
            raise CoordinationError('PRE_DISPATCH_REJECTED')
        request.extensions['broker_dispatched'] = True
        harness.posts.append(request)
        if harness.lose_response:
            raise RuntimeError('fake response lost after dispatch')
        if request.url.path.endswith('/cancel'):
            result = {'orderId': 'cancel-order'}
        else:
            payload = json.loads(request.content)
            result = {'orderId': 'broker-order', 'clientOrderId': payload['clientOrderId']}
        return httpx.Response(200, json={'result': result}, request=request)


class OfflineReads:
    def __init__(self, controls, harness):
        super().__init__(controls, settings=SimpleNamespace(toss_account_seq='offline-test-account'))
        self.harness = harness
        http = OfflineSharedHTTP(harness)
        self.client = SimpleNamespace(http=http, c=self.settings,
            _coordinated_http=SimpleNamespace(deadline=lambda: 1_000_000.0))

    async def __aenter__(self):
        # Intentionally bypass all socket, credential, and real client creation.
        return self

    async def __aexit__(self, *exc):
        return None

    async def snapshot(self, code):
        return await self.harness.reader.snapshot(code)

    async def reservation_snapshot(self, code, currency):
        return await self.harness.reader.reservation_snapshot(code, currency)

    async def lookup(self, broker_id):
        return await self.harness.reader.lookup(broker_id)


class OfflineKRBroker(OfflineReads, ManualBroker):
    pass


class OfflineUSBroker(OfflineReads, USManualBroker):
    pass


class Harness:
    def __init__(self, service, reader):
        self.service, self.reader = service, reader
        self.auth_calls = 0
        self.posts = []
        self.phase = 'rate'
        self.change = None
        self.lose_response = False
        adapter = OfflineUSBroker if service.currency == 'USD' else OfflineKRBroker
        service.factory = lambda controls: adapter(controls, self)


def setup_us(tmp_path):
    context, reader, service = us_setup(tmp_path)
    clock = [service.clock()]
    service.clock = lambda: clock[0]
    original = deepcopy(reader.snapshot.return_value)

    async def fresh(code):
        snapshot = deepcopy(original)
        snapshot['prices'][0]['timestamp'] = clock[0].isoformat()
        snapshot['book']['timestamp'] = clock[0].isoformat()
        snapshot['cash_at'] = clock[0].isoformat()
        return snapshot

    reader.snapshot.side_effect = fresh
    return context, service, clock, original, Harness(service, reader)


async def confirm(service, context, review_id):
    return await service.handle('실주문확인', context, review_id=review_id, confirmation='실제매수')


@pytest.mark.asyncio
async def test_us_uses_latest_confirm_snapshot_and_exact_payload_once(tmp_path):
    context, service, clock, _, harness = setup_us(tmp_path)
    review_id = await review(service, context, tmp_path)
    # The saved review quotes expire, but confirmation gets a fresh snapshot.
    clock[0] += timedelta(seconds=60)
    result = await confirm(service, context, review_id)
    assert result['status'] == 'ACCEPTED'
    assert harness.auth_calls == 1 and len(harness.posts) == 1
    request = harness.posts[0]
    assert request.url.path == '/api/v1/orders'
    assert request.headers['X-Tossinvest-Account'] == 'offline-test-account'
    assert json.loads(request.content) == {
        'clientOrderId': rows(service)[review_id]['client_id'], 'symbol': 'NVDA',
        'side': 'BUY', 'orderType': 'LIMIT', 'timeInForce': 'DAY',
        'quantity': '2', 'price': '120.55',
    }
    assert (await confirm(service, context, review_id))['status'] == 'ACCEPTED'
    assert harness.auth_calls == 1 and len(harness.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['auth', 'rate'])
@pytest.mark.parametrize('delay,accepted', [(30, True), (30.001, False)])
async def test_us_quote_age_boundary_after_auth_or_rate_wait(tmp_path, phase, delay, accepted):
    context, service, clock, _, harness = setup_us(tmp_path)
    review_id = await review(service, context, tmp_path)
    harness.phase = phase
    harness.change = lambda: clock.__setitem__(0, clock[0] + timedelta(seconds=delay))
    result = await confirm(service, context, review_id)
    assert result['status'] == ('ACCEPTED' if accepted else 'REJECTED')
    if not accepted:
        assert rows(service)[review_id]['rejection_stage'] == 'PRE_DISPATCH'
        assert '전송 전 보류 · 주문 전송 없음' in result['content']
        assert '증권사 거절' not in result['content']
    assert harness.auth_calls == 1 and len(harness.posts) == int(accepted)
    assert rows(service)[review_id]['filled'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['auth', 'rate'])
@pytest.mark.parametrize('boundary', ['review_expiry', 'session_end', 'kst_midnight'])
async def test_us_time_boundaries_reject_with_fresh_quotes(tmp_path, phase, boundary):
    context, service, clock, original, harness = setup_us(tmp_path)
    if boundary == 'session_end':
        clock[0] = instant(original['calendar']['today']['regularMarket']['endTime']) - timedelta(seconds=2)
    elif boundary == 'kst_midnight':
        clock[0] = clock[0].replace(day=29, hour=23, minute=59, second=59)
    review_id = await review(service, context, tmp_path)
    if boundary == 'review_expiry':
        clock[0] += timedelta(seconds=119)
    elif boundary == 'session_end':
        clock[0] += timedelta(seconds=1)
    harness.phase = phase
    harness.change = lambda: clock.__setitem__(0, clock[0] + timedelta(seconds=1))
    assert (await confirm(service, context, review_id))['status'] == 'REJECTED'
    assert harness.auth_calls == 1 and harness.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['auth', 'rate'])
@pytest.mark.parametrize('change', ['controls', 'account', 'durable_intent', 'owner'])
async def test_us_revocation_or_identity_change_after_wait_blocks_wire(tmp_path, phase, change):
    context, service, _, _, harness = setup_us(tmp_path)
    review_id = await review(service, context, tmp_path)
    changed_bytes = []

    def mutate():
        if change in ('controls', 'account'):
            path = service.directory / 'manual-live.json'
            controls = read_json(path)
            if change == 'controls':
                controls['enabled'] = False
            else:
                controls['account_fingerprint'] = 'b' * 64
            write_private_json(path, controls)
        elif change == 'durable_intent':
            mutate_durable(service, review_id, quantity=3)
            changed_bytes.append((service.directory / 'manual-orders.json').read_bytes())
        else:
            context['user_id'] = '1554000000000000099'

    harness.phase, harness.change = phase, mutate
    if change == 'durable_intent':
        with pytest.raises(ValueError, match='MANUAL_LEDGER_CHANGED'):
            await confirm(service, context, review_id)
        assert (service.directory / 'manual-orders.json').read_bytes() == changed_bytes[0]
        assert rows(service)[review_id]['status'] == 'SUBMITTING'
        assert rows(service)[review_id]['quantity'] == 3
    else:
        assert (await confirm(service, context, review_id))['status'] == 'REJECTED'
    assert harness.auth_calls == 1 and harness.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['KR', 'US'])
async def test_shared_reservation_survives_review_expiry_and_submits_once(tmp_path, market):
    context, reader, service, clock, opening = reservation_setup(tmp_path, market)
    harness = Harness(service, reader)
    review_id = await reserve(service, context)
    clock[0] = opening + timedelta(seconds=2)
    assert clock[0] > instant(rows(service)[review_id]['expires_at'])
    await service.process_reservations()
    assert rows(service)[review_id]['status'] == 'ACCEPTED'
    await service.process_reservations()
    assert harness.auth_calls == 1 and len(harness.posts) == 1
    payload = json.loads(harness.posts[0].content)
    assert payload['price'] == ('120.55' if market == 'US' else '10000')
    assert payload['quantity'] == '2'


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['KR', 'US'])
@pytest.mark.parametrize('phase', ['auth', 'rate'])
async def test_reservation_deadline_rechecked_after_wait_then_never_retried(tmp_path, market, phase):
    context, reader, service, clock, opening = reservation_setup(tmp_path, market)
    harness = Harness(service, reader)
    review_id = await reserve(service, context)
    deadline = instant(rows(service)[review_id]['reservation']['deadline'])
    clock[0] = deadline - timedelta(seconds=1)
    harness.phase = phase
    harness.change = lambda: clock.__setitem__(0, deadline)
    await service.process_reservations()
    assert rows(service)[review_id]['status'] == 'REJECTED'
    assert harness.auth_calls == 1 and harness.posts == []
    await service.process_reservations()
    assert harness.auth_calls == 1 and harness.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['KR', 'US'])
@pytest.mark.parametrize('drift', ['durable_confirmation', 'memory_status'])
async def test_reservation_intent_drift_preserves_journal(tmp_path, market, drift):
    context, reader, service, clock, opening = reservation_setup(tmp_path, market)
    harness = Harness(service, reader)
    review_id = await reserve(service, context)
    clock[0] = opening + timedelta(seconds=2)
    changed_bytes = []
    active = {}
    original_ledger = service.ledger

    @contextmanager
    def capture_ledger():
        with original_ledger() as (ledger, save):
            active['orders'] = ledger['orders']
            yield ledger, save

    service.ledger = capture_ledger

    def mutate():
        if drift == 'durable_confirmation':
            mutate_durable(service, review_id, reservation_confirmed_at=None)
        else:
            active['orders'][review_id]['status'] = 'RESERVED'
        changed_bytes.append((service.directory / 'manual-orders.json').read_bytes())

    harness.change = mutate
    with pytest.raises(ValueError, match='MANUAL_LEDGER_CHANGED'):
        await service.process_reservations()
    assert (service.directory / 'manual-orders.json').read_bytes() == changed_bytes[0]
    assert rows(service)[review_id]['status'] == 'SUBMITTING'
    if drift == 'durable_confirmation':
        assert rows(service)[review_id]['reservation_confirmed_at'] is None
    else:
        assert rows(service)[review_id]['reservation_confirmed_at']
    assert harness.auth_calls == 1 and harness.posts == []


@pytest.mark.asyncio
async def test_us_cancel_while_disarmed_uses_fresh_lookup_not_expired_buy_review(tmp_path):
    context, service, clock, _, harness = setup_us(tmp_path)
    review_id = await review(service, context, tmp_path)
    assert (await confirm(service, context, review_id))['status'] == 'ACCEPTED'
    path = service.directory / 'manual-live.json'
    controls = read_json(path)
    controls['enabled'] = False
    write_private_json(path, controls)
    clock[0] += timedelta(minutes=5)
    result = await service.handle('실주문취소', context, review_id=review_id, confirmation='잔량취소')
    assert result['status'] == 'CANCEL_SENT'
    assert harness.auth_calls == 2 and len(harness.posts) == 2
    assert harness.posts[-1].url.path == '/api/v1/orders/broker-order/cancel'
    assert json.loads(harness.posts[-1].content) == {}
    assert rows(service)[review_id]['broker_id'] == 'broker-order'
    assert rows(service)[review_id]['cancel_id'] == 'cancel-order'
    await service.handle('실주문취소', context, review_id=review_id, confirmation='잔량취소')
    assert len(harness.posts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['auth', 'rate'])
async def test_us_cancel_ownership_change_after_wait_blocks_wire(tmp_path, phase):
    context, service, _, _, harness = setup_us(tmp_path)
    review_id = await review(service, context, tmp_path)
    await confirm(service, context, review_id)
    harness.phase = phase
    harness.change = lambda: context.update(user_id='1554000000000000099')
    result = await service.handle('실주문취소', context, review_id=review_id, confirmation='잔량취소')
    assert result['status'] == 'CANCEL_REJECTED'
    assert harness.auth_calls == 2 and len(harness.posts) == 1


@pytest.mark.asyncio
async def test_us_response_loss_after_dispatch_remains_unknown_without_retry(tmp_path):
    context, service, _, _, harness = setup_us(tmp_path)
    review_id = await review(service, context, tmp_path)
    harness.lose_response = True
    with pytest.raises(OrderUncertain):
        await confirm(service, context, review_id)
    assert rows(service)[review_id]['status'] == 'UNKNOWN'
    assert harness.auth_calls == 1 and len(harness.posts) == 1
    assert (await confirm(service, context, review_id))['status'] == 'UNKNOWN'
    assert harness.auth_calls == 1 and len(harness.posts) == 1


@pytest.mark.asyncio
async def test_us_lost_cancel_response_never_retries_even_with_new_interaction(tmp_path):
    context, service, _, _, harness = setup_us(tmp_path)
    review_id = await review(service, context, tmp_path)
    await confirm(service, context, review_id)
    harness.lose_response = True
    with pytest.raises(OrderUncertain):
        await service.handle('실주문취소', context, review_id=review_id, confirmation='잔량취소')
    assert rows(service)[review_id]['status'] == 'CANCEL_UNKNOWN'
    assert harness.auth_calls == 2 and len(harness.posts) == 2
    harness.lose_response = False
    newer = {**context, 'interaction_id': str(int(context['interaction_id']) + 1)}
    result = await service.handle('실주문취소', newer, review_id=review_id, confirmation='잔량취소')
    assert result['status'] == 'CANCEL_UNKNOWN'
    assert rows(service)[review_id]['broker_id'] == 'broker-order'
    assert harness.auth_calls == 2 and len(harness.posts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('revoke_during_auth', [False, True])
async def test_us_service_through_actual_shared_coordinator_mock_transport(
        tmp_path, client_factory, revoke_during_auth):
    """Use actual adapter, BrokerHTTP and coordinator; only raw HTTP is mocked."""
    context, service, _, _, harness = setup_us(tmp_path)
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == '/oauth2/token':
            assert rows(service)[review_id]['status'] == 'SUBMITTING'
            if revoke_during_auth:
                path = service.directory / 'manual-live.json'
                controls = read_json(path)
                controls['enabled'] = False
                write_private_json(path, controls)
            return httpx.Response(200, json={'access_token': 'fake-token', 'expires_in': 3600})
        assert request.url.path == '/api/v1/orders'
        assert request.extensions['broker_dispatched'] is True
        assert request.headers['Authorization'] == 'Bearer fake-token'
        assert request.headers['X-Tossinvest-Account'] == 'fake-account'
        payload = json.loads(request.content)
        assert payload['symbol'] == 'NVDA' and payload['price'] == '120.55'
        assert payload['quantity'] == '2'
        return httpx.Response(200, json={'result': {
            'orderId': 'broker-order', 'clientOrderId': payload['clientOrderId']}})

    client = client_factory(handler)

    def broker_factory(controls):
        broker = OfflineUSBroker(controls, harness)
        # Fake snapshot reads avoid sockets; all write/auth dispatch uses the
        # actual TossClient -> BrokerHTTP -> BrokerCoordinator -> MockTransport.
        broker.client, broker.settings = client, client.c
        return broker

    service.factory = broker_factory
    try:
        review_id = await review(service, context, tmp_path)
        assert sent == []
        result = await confirm(service, context, review_id)
        assert result['status'] == ('REJECTED' if revoke_during_auth else 'ACCEPTED')
        expected = ['/oauth2/token']
        if not revoke_during_auth:
            expected.append('/api/v1/orders')
            assert (await confirm(service, context, review_id))['status'] == 'ACCEPTED'
        assert [request.url.path for request in sent] == expected
        assert rows(service)[review_id]['filled'] == 0
    finally:
        await client.close()
