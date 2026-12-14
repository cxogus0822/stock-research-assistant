"""Actual caller/runtime/transport integration with fake sockets and broker HTTP."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

import backend.app.briefing as briefing
import backend.app.broker_http as shared
import backend.app.broker_runtime as runtime_module
import backend.app.korean_market_data as kr_market
import backend.app.korean_order_preview as kr_preview
import backend.app.korean_universe as kr_universe
import backend.app.morning_sources as morning
import backend.app.us_briefing as us_briefing
from backend.app.broker_runtime import BrokerRuntime, broker_session
from backend.app.config import Settings
from backend.app.korean_manual_broker import DispatchRejected, ManualBroker, account_fingerprint
from backend.app.korean_research import KST
from backend.app.toss import BrokerError, TossClient
from backend.app.us_manual_orders import USManualBroker

pytestmark = pytest.mark.asyncio

CALLERS = ('universe', 'calendar', 'briefing', 'kr_market', 'preview', 'us_market')
SCHEDULE = {'date': '2026-10-27', 'open_at': '2026-10-27T09:30:00-04:00',
            'previous_session': '2026-10-26'}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    ports, requests, clients, markers = [], [], [], []
    config = Settings(_env_file=None, data_source='toss', dry_run=True,
                      toss_client_id='synthetic-runtime-client',
                      toss_client_secret='synthetic-runtime-secret',
                      toss_account_seq='synthetic-runtime-account')
    state = SimpleNamespace(config=config, ports=ports, requests=requests,
                            clients=clients, markers=markers, after_get=None,
                            externally_busy=False)

    class FakePort:
        def __init__(self):
            self.closed = False
            self.address = None
            ports.append(self)

        def bind(self, address):
            assert address == ('127.0.0.1', 18764)
            if state.externally_busy or any(p is not self and p.address and not p.closed for p in ports):
                raise OSError('synthetic occupied port')
            self.address = address

        def getsockname(self):
            if self.closed or self.address is None:
                raise OSError('synthetic closed port')
            return self.address

        def close(self):
            self.closed = True

    # Replace the runtime module's reference, never the real socket module.
    monkeypatch.setattr(runtime_module, 'socket', SimpleNamespace(socket=FakePort))
    monkeypatch.setattr(shared, 'GLOBAL_INTERVAL', 0)
    monkeypatch.setattr(shared, 'GROUP_INTERVALS', dict.fromkeys(shared.GROUP_INTERVALS, 0))
    state.runtime = BrokerRuntime(tmp_path / 'shared', config)

    def stock(symbol='005930', market='KOSPI'):
        return {'symbol': symbol, 'name': 'Synthetic company', 'market': market,
                'currency': 'KRW', 'status': 'ACTIVE', 'securityType': 'STOCK',
                'isCommonShare': True,
                'koreanMarketDetail': {'liquidationTrading': False,
                                       'krxTradingSuspended': False, 'nxtSupported': False}}

    async def handler(request):
        requests.append(request)
        if state.runtime._sentinel is not None:
            markers.append(state.runtime._sentinel.coordinator._foreground_pending())
        path, now = request.url.path, datetime.now(KST)
        if path == '/oauth2/token':
            return httpx.Response(200, json={'access_token': 'synthetic-token', 'expires_in': 3600})
        assert request.headers['Authorization'] == 'Bearer synthetic-token'
        assert path.startswith('/api/v1/')
        endpoint = path.removeprefix('/api/v1/')
        if endpoint == 'stocks/all':
            market = request.url.params['market']
            symbol = {'KOSPI': '005930', 'KOSDAQ': '0035S0', 'NASDAQ': 'NVDA',
                      'NYSE': 'IBM', 'AMEX': 'FAKEA'}[market]
            data = [stock(symbol, market)]
        elif endpoint.startswith('market-calendar/'):
            day = request.url.params['date']
            session = {'startTime': day + 'T09:00:00+09:00',
                       'endTime': day + 'T15:30:00+09:00'}
            if endpoint.endswith('/US'):
                session = {'startTime': day + 'T09:30:00-04:00',
                           'endTime': day + 'T16:00:00-04:00'}
            data = {'today': {'date': day, 'regularMarket': session,
                              'integrated': {'regularMarket': session}}}
        elif endpoint == 'holdings':
            data = {'items': []}
        elif endpoint == 'prices':
            symbols = request.url.params['symbols'].split(',')
            data = [{'symbol': symbol, 'lastPrice': '10000',
                     'currency': 'KRW' if symbol == '005930' else 'USD',
                     'timestamp': now.isoformat()} for symbol in symbols]
        elif endpoint == 'buying-power':
            data = {'currency': request.url.params['currency'], 'cashBuyingPower': '1000000'}
        elif endpoint == 'stocks':
            data = [stock(symbol) for symbol in request.url.params['symbols'].split(',')]
        elif endpoint.endswith('/warnings'):
            data = []
        elif endpoint == 'commissions':
            data = [{'marketCountry': 'KR', 'commissionRate': '0.00015'}]
        elif endpoint == 'price-limits':
            data = {'currency': 'KRW', 'timestamp': now.isoformat(),
                    'lowerLimitPrice': '7000', 'upperLimitPrice': '13000'}
        elif endpoint == 'orderbook':
            data = {'currency': 'KRW', 'timestamp': now.isoformat(),
                    'asks': [{'price': '10000', 'volume': '10'}],
                    'bids': [{'price': '9990', 'volume': '10'}]}
        elif endpoint == 'rankings':
            data = {'rankedAt': now.isoformat(), 'rankings': [
                {'symbol': '005930', 'rank': 1, 'currency': 'KRW', 'tradingAmount': '1000000'}]}
        elif endpoint == 'candles':
            data = {'candles': [{'currency': 'KRW', 'timestamp': '2026-10-26T00:00:00+09:00',
                                 'closePrice': '10000'}]}
        elif endpoint == 'orders' and request.method == 'POST':
            data = {'orderId': 'fake-order', 'clientOrderId': json.loads(request.content)['clientOrderId']}
        elif endpoint.startswith('orders/') and endpoint.endswith('/cancel'):
            data = {'orderId': 'fake-cancel'}
        else:
            pytest.fail(f'Unexpected synthetic broker endpoint: {endpoint}')
        return httpx.Response(200, json={'result': data})

    def factory(settings, **kwargs):
        assert 'transport' not in kwargs
        client = TossClient(settings, transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        get = client.get

        async def intercepted_get(path, *args, **options):
            result = await get(path, *args, **options)
            if state.after_get is not None:
                await state.after_get(path, result)
            return result

        client.get = intercepted_get
        return client

    state.factory = factory
    for module in (kr_market, kr_preview, kr_universe, morning, us_briefing):
        monkeypatch.setattr(module, 'Settings', lambda: config)
    monkeypatch.setattr(morning, 'TossClient', factory)
    monkeypatch.setattr(us_briefing, 'TossClient', factory)
    yield state
    assert all(client.http.is_closed for client in clients)
    assert all(port.closed for port in ports)


async def invoke(name, harness, runtime):
    if name == 'universe':
        return await kr_universe.collect_universe(client_factory=harness.factory, runtime=runtime)
    if name == 'calendar':
        return await morning.market_calendar(datetime.now(KST).date(), runtime=runtime)
    if name == 'briefing':
        return await briefing.broker_inputs(harness.config, datetime.now(KST), ['SOXL'],
                                           harness.factory, runtime=runtime)
    if name == 'kr_market':
        return await kr_market.collect_market_snapshot(count=1, client_factory=harness.factory, runtime=runtime)
    if name == 'preview':
        return await kr_preview.read_snapshot('005930', client_factory=harness.factory, runtime=runtime)
    if name == 'us_market':
        return await us_briefing.collect_market(SCHEDULE, runtime=runtime)
    raise AssertionError(name)


async def test_actual_read_callers_share_token_without_rebinding_or_leaking_foreground(harness):
    results = {}
    async with harness.runtime:
        port = harness.ports[0]
        for name in CALLERS:
            results[name] = await invoke(name, harness, harness.runtime)
            assert not harness.runtime._sentinel.coordinator._foreground_pending()
            assert not port.closed
            assert len(harness.ports) == 1
            assert harness.clients[-1].http.is_closed
        assert len([request for request in harness.requests if request.url.path == '/oauth2/token']) == 1
        assert len(harness.clients) == len(CALLERS)
        assert all(harness.markers)
        assert all(request.method == 'GET' for request in harness.requests if request.url.path != '/oauth2/token')
        assert results['universe']['counts'] == {'KOSPI': 1, 'KOSDAQ': 1}
        assert results['calendar']['today']['date'] == datetime.now(KST).date().isoformat()
        assert results['briefing']['account_status'] == 'FETCHED'
        assert results['kr_market']['instruments'][0]['code'] == '005930'
        assert results['preview']['source'] == 'TOSS_READ_ONLY'
        assert set(results['us_market']) == {'NVDA', 'IBM', 'FAKEA'}
    assert port.closed


async def test_foreground_caller_scope_blocks_background_between_individual_gets(harness):
    between, release, background_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def after_get(path, _):
        if path == 'stocks/all' and not between.is_set():
            between.set()
            await release.wait()

    harness.after_get = after_get
    async with harness.runtime:
        foreground = asyncio.create_task(invoke('universe', harness, harness.runtime))
        background = None
        try:
            await asyncio.wait_for(between.wait(), 1)
            assert harness.runtime._sentinel.coordinator._foreground_pending()
            sent_before = len(harness.requests)

            async def read_background():
                async with broker_session(harness.config, runtime=harness.runtime,
                                          client_factory=harness.factory, priority='background') as client:
                    background_started.set()
                    return await client.get('market-calendar/KR', {'date': '2026-10-27'})

            background = asyncio.create_task(read_background())
            await asyncio.wait_for(background_started.wait(), 1)
            await asyncio.sleep(.05)
            assert not background.done()
            assert len(harness.requests) == sent_before
            release.set()
            await asyncio.wait_for(foreground, 1)
            result = await asyncio.wait_for(background, 1)
            assert result['today']['date'] == '2026-10-27'
            assert not harness.markers[-1]
            assert not harness.runtime._sentinel.coordinator._foreground_pending()
        finally:
            release.set()
            for task in (foreground, background):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (foreground, background) if task is not None),
                                 return_exceptions=True)


@pytest.mark.parametrize('name', CALLERS)
async def test_invalid_runtime_never_falls_back_to_legacy_or_cached_account(harness, monkeypatch, name):
    monkeypatch.setattr(briefing, 'cached_account', lambda *_: pytest.fail('No cached fallback for explicit runtime'))
    with pytest.raises(BrokerError, match='BROKER_RUNTIME_REQUIRED'):
        await invoke(name, harness, object())
    assert harness.ports == []
    assert harness.clients == []
    assert harness.requests == []


@pytest.mark.parametrize('name', ['preview', 'kr_market'])
async def test_invalid_input_refuses_before_settings_factory_or_runtime(harness, monkeypatch, name):
    module = kr_preview if name == 'preview' else kr_market
    monkeypatch.setattr(module, 'Settings', lambda: pytest.fail('Invalid input must not load settings'))
    with pytest.raises(ValueError, match='INVALID_CODE|INVALID_COUNT'):
        if name == 'preview':
            await kr_preview.read_snapshot('../bad', client_factory=harness.factory, runtime=harness.runtime)
        else:
            await kr_market.collect_market_snapshot(count=True, client_factory=harness.factory, runtime=harness.runtime)
    assert harness.ports == [] and harness.clients == [] and harness.requests == []


@pytest.mark.parametrize('name', ['calendar', 'universe', 'kr_market', 'preview', 'us_market'])
async def test_read_only_configuration_refuses_before_client_or_lock(harness, name):
    harness.config.dry_run = False
    with pytest.raises(ValueError, match='READ_ONLY_.*CONFIGURATION_REQUIRED'):
        await invoke(name, harness, harness.runtime)
    assert harness.ports == [] and harness.clients == [] and harness.requests == []


@pytest.mark.parametrize('name', ['briefing', 'preview'])
async def test_legacy_busy_preserves_each_caller_behavior_without_client(harness, monkeypatch, name):
    harness.externally_busy = True
    cached = {'mode': 'SYNTHETIC_CACHE'}
    monkeypatch.setattr(briefing, 'cached_account', lambda *_: cached)
    if name == 'briefing':
        assert await invoke(name, harness, None) is cached
    else:
        with pytest.raises(ValueError, match='BROKER_BUSY'):
            await invoke(name, harness, None)
    assert len(harness.ports) == 1 and harness.ports[0].closed
    assert harness.clients == [] and harness.requests == []


@pytest.mark.parametrize('name', ['briefing', 'preview'])
async def test_constructor_oserror_is_not_mislabeled_as_busy_or_cache(harness, monkeypatch, name):
    def broken(_):
        raise OSError('SYNTHETIC_CLIENT_CONSTRUCTION_FAILURE')

    harness.factory = broken
    monkeypatch.setattr(briefing, 'cached_account', lambda *_: pytest.fail('Constructor error is not a busy port'))
    with pytest.raises(OSError, match='SYNTHETIC_CLIENT_CONSTRUCTION_FAILURE'):
        await invoke(name, harness, None)
    assert len(harness.ports) == 1 and harness.ports[0].closed
    assert harness.clients == [] and harness.requests == []


def manual_controls(config):
    return {
        "enabled": True,
        "account_fingerprint": account_fingerprint(config),
        "max_order_krw": 1_000_000,
        "max_order_usd": 500,
    }


def manual_payload(broker_type):
    return {
        "clientOrderId": "manual-" + "a" * 24,
        "symbol": "005930" if broker_type is ManualBroker else "AAPL",
        "side": "BUY",
        "orderType": "LIMIT",
        "timeInForce": "DAY",
        "quantity": "1",
        "price": "10000" if broker_type is ManualBroker else "100",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("broker_type", [ManualBroker, USManualBroker])
async def test_manual_adapters_share_runtime_ownership_and_keep_dispatch_guard(harness, broker_type):
    payload = manual_payload(broker_type)
    async with harness.runtime:
        assert len(harness.ports) == 1
        port = harness.ports[0]
        assert not port.closed
        broker = broker_type(
            manual_controls(harness.config), settings=harness.config,
            client_factory=harness.factory, runtime=harness.runtime,
        )
        async with broker:
            client = broker.client
            assert client._coordinated_http is not None
            assert not client.http.is_closed
            assert len(harness.ports) == 1
            before = len(harness.requests)
            with pytest.raises(DispatchRejected, match="MANUAL_NOT_AUTHORIZED"):
                await broker.submit(payload, before_send=lambda: False)
            assert len(harness.requests) == before

            result = await broker.submit(payload, before_send=lambda: True)
            assert isinstance(result["orderId"], str) and result["orderId"]
            assert result["clientOrderId"] == payload["clientOrderId"]
            assert [request.url.path for request in harness.requests[before:]] == [
                "/oauth2/token", "/api/v1/orders",
            ]
            assert not port.closed
        assert client.http.is_closed
        assert len(harness.ports) == 1
        assert not port.closed
    assert port.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("broker_type", [ManualBroker, USManualBroker])
async def test_manual_wrong_account_refuses_before_client_creation(harness, broker_type):
    calls = []

    def factory(config, **kwargs):
        calls.append((config, kwargs))
        return harness.factory(config, **kwargs)

    controls = manual_controls(harness.config)
    controls["account_fingerprint"] = "b" * 64
    assert controls["account_fingerprint"] != account_fingerprint(harness.config)
    async with harness.runtime:
        port = harness.ports[0]
        before = len(harness.requests)
        broker = broker_type(
            controls, settings=harness.config, client_factory=factory, runtime=harness.runtime,
        )
        with pytest.raises(ValueError, match="MANUAL_ACCOUNT_CONFIGURATION_CHANGED"):
            async with broker:
                pytest.fail("A mismatched account must never enter a broker session")
        assert calls == []
        assert len(harness.requests) == before
        assert len(harness.ports) == 1
        assert not port.closed
    assert port.closed

