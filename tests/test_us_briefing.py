import copy
import hashlib
import json
from datetime import datetime, timedelta

import httpx
import pytest

from backend.app.discord_commands import APPLICATION_ID, CommandService, write_private_json
from backend.app.korean_research import KST
from backend.app.us_briefing import (
    NY,
    compile_report,
    phase,
    price_plan,
    select_market_originals,
    session_schedule,
)
from backend.app.us_delivery import deliver_us, validate_us_artifact
from backend.app.us_sources import OriginalText, feed_items, safe_url


def config():
    return {'application_id': APPLICATION_ID, 'owner_user_id': '11111111111111111',
            'guild_id': '22222222222222222', 'channel_id': '33333333333333333',
            'us_channel_id': '44444444444444444', 'live_trading_enabled': False,
            'send_enabled': True, 'schedule_enabled': True, 'us_send_enabled': True,
            'us_schedule_enabled': True, 'bot_token': 'test'}


def artifact(now):
    schedule = session_schedule(now)
    pages = ['미국 브리핑']
    return {'date': schedule['date'], 'status': 'READY', 'report': {'schedule': schedule},
            'information_cutoff': (now - timedelta(minutes=15)).isoformat(),
            'generated_at': (now - timedelta(minutes=5)).isoformat(), 'pages': pages,
            'content_sha256': hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode()).hexdigest()}


@pytest.mark.parametrize('day,hour', [('2026-09-29', 22), ('2026-12-01', 23),
                                    ('2026-03-06', 23), ('2026-03-09', 22),
                                    ('2026-10-30', 22), ('2026-11-02', 23)])
def test_dst_schedule(day, hour):
    now = datetime.fromisoformat(day + 'T18:00:00+09:00')
    schedule = session_schedule(now)
    send = datetime.fromisoformat(schedule['send_at'])
    assert send.astimezone(KST).hour == hour
    assert send.astimezone(KST).minute == 0
    assert phase(send, schedule) == 'SEND'
    assert phase(send + timedelta(minutes=20), schedule) == 'IDLE'
    assert datetime.fromisoformat(schedule['open_at']) - send == timedelta(minutes=30)
    assert datetime.fromisoformat(schedule['open_at']) - datetime.fromisoformat(schedule['prepare_at']) == timedelta(hours=4)
    assert datetime.fromisoformat(schedule['open_at']) - datetime.fromisoformat(schedule['refresh_at']) == timedelta(hours=2)
    assert phase(datetime.fromisoformat(schedule['prepare_at']), schedule) == 'PREPARE'
    assert phase(datetime.fromisoformat(schedule['refresh_at']), schedule) == 'REFRESH'


@pytest.mark.parametrize('day', ['2026-09-26', '2026-12-25', '2026-11-26'])
def test_us_holidays(day):
    now = datetime.fromisoformat(day + 'T20:00:00+09:00')
    schedule = session_schedule(now)
    assert phase(now, schedule) == 'CLOSED'


def test_early_close_and_weekend_window():
    schedule = session_schedule(datetime(2026, 11, 27, 20, tzinfo=KST))
    assert datetime.fromisoformat(schedule['send_at']).astimezone(NY).hour == 9
    assert schedule['previous_session'] == '2026-11-25'
    monday = session_schedule(datetime(2026, 9, 28, 20, tzinfo=KST))
    assert monday['previous_session'] == '2026-09-25'


def test_artifact_rejects_stale_mutated_and_late():
    now = datetime(2026, 9, 29, 22, 0, tzinfo=KST)
    schedule = session_schedule(now)
    a = artifact(now)
    assert validate_us_artifact(a, now, schedule) == a['pages']
    bad = copy.deepcopy(a)
    bad['date'] = '2026-09-28'
    with pytest.raises(ValueError):
        validate_us_artifact(bad, now, schedule)
    bad = copy.deepcopy(a)
    bad['pages'][0] = 'changed'
    with pytest.raises(ValueError):
        validate_us_artifact(bad, now, schedule)
    bad = copy.deepcopy(a)
    bad['information_cutoff'] = (now - timedelta(hours=4)).isoformat()
    with pytest.raises(ValueError):
        validate_us_artifact(bad, now, schedule)
    bad = copy.deepcopy(a)
    bad['generated_at'] = (now + timedelta(minutes=1)).isoformat()
    with pytest.raises(ValueError):
        validate_us_artifact(bad, now + timedelta(minutes=2), schedule)


def test_channel_routing_preserves_order_authorization(tmp_path):
    from backend.app.discord_commands import authorized
    c = config()
    context = {'application_id': c['application_id'], 'user_id': c['owner_user_id'],
               'guild_id': c['guild_id'], 'channel_id': c['us_channel_id'], 'interaction_id': '55555555555555555'}
    service = CommandService(c, tmp_path)
    assert not authorized(c, context)  # Trading services retain domestic-only authorization.
    assert service.handle('브리핑', context)['status'] == 'US_BRIEFING_VIEW'
    assert service.handle('매수검토', context)['status'] == 'UNKNOWN_COMMAND'
    assert service.handle('브리핑', {**context, 'user_id': '66666666666666666'})['status'] == 'DENIED'
    assert service.handle('브리핑', {**context, 'guild_id': '66666666666666666'})['status'] == 'DENIED'
    assert not (tmp_path / 'requests').exists()


@pytest.mark.asyncio
async def test_delivery_routes_us_once_and_stops_uncertain(tmp_path):
    now = datetime(2026, 9, 29, 22, 0, tzinfo=KST)
    write_private_json(tmp_path / 'ready.json', artifact(now))
    posted = []

    def handler(request):
        assert request.url.path == '/channels/44444444444444444' + ('/messages' if request.method == 'POST' else '')
        if request.method == 'GET':
            return httpx.Response(200, json={'guild_id': config()['guild_id'], 'type': 0})
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={'channel_id': config()['us_channel_id'], 'id': '77777777777777777'})
    async with httpx.AsyncClient(base_url='https://discord.com', transport=httpx.MockTransport(handler)) as http:
        assert await deliver_us(config(), tmp_path, now, session_schedule(now), http=http) == 'SENT'
        assert await deliver_us(config(), tmp_path, now, session_schedule(now), http=http) == 'SENT'
    assert len(posted) == 1
    assert posted[0]['allowed_mentions'] == {'parse': []}
    path = tmp_path / 'delivery-us-2026-09-29-preopen.json'
    write_private_json(path, {'status': 'UNCERTAIN'})
    async with httpx.AsyncClient(base_url='https://discord.com', transport=httpx.MockTransport(handler)) as http:
        assert await deliver_us(config(), tmp_path, now, session_schedule(now), http=http) == 'UNCERTAIN'
    assert len(posted) == 1


def test_price_plan_usd_and_bad_basis():
    candles = []
    for i in range(40):
        d = datetime(2026, 7, 1) + timedelta(days=i)
        c = 50 + i * .1
        candles.append({'timestamp': d.isoformat() + '-04:00', 'currency': 'USD',
                        'openPrice': str(c), 'highPrice': str(c + 1), 'lowPrice': str(c - 1), 'closePrice': str(c)})
    page = {'candles': candles}
    expected = candles[-1]['timestamp'][:10]
    plan = price_plan(page, page, expected, '2026-09-29')
    assert plan['currency'] == 'USD' and plan['executable'] is False
    assert plan['status'] in ('WAIT', 'CONDITIONAL')
    assert plan['close'] == 53.9
    changed = copy.deepcopy(page)
    changed['candles'][-1]['closePrice'] = '54'
    assert price_plan(page, changed, expected, '2026-09-29')['status'] == 'UNAVAILABLE'
    assert price_plan(page, page, '2026-09-28', '2026-09-29')['status'] == 'UNAVAILABLE'


def test_sources_reject_external_url_future_and_scripts():
    with pytest.raises(ValueError):
        safe_url('https://www.globenewswire.com.evil.test/article')
    with pytest.raises(ValueError):
        safe_url('http://127.0.0.1/')
    parser = OriginalText()
    parser.feed('<div itemprop="articleBody">Real text<script>bad</script><p>Company facts</p></div>outside')
    assert parser.parts == ['Real text', 'Company facts']
    raw = b'<rss><channel><item><link>https://www.globenewswire.com/x</link><title>Future</title><pubDate>Wed, 30 Sep 2026 12:00 GMT</pubDate></item></channel></rss>'
    assert feed_items(raw, ('companies', 'Issuer', ''), datetime(2026, 9, 29, tzinfo=KST)) == []


def test_report_rejects_fabricated_or_cross_company_evidence():
    now = datetime(2026, 9, 29, 20, tzinfo=KST)
    packets = [{'symbol': 'ABC', 'name': 'ABC', 'originals': [{'id': 'real', 'text': 'actual statement by issuer'}],
                'plan': {'status': 'UNAVAILABLE'}}]
    note = {'symbol': 'ABC', 'ids': ['fake'], 'action': '관찰',
            **{k: '확인 필요' for k in ('conclusion', 'impact', 'risk', 'invalidation', 'next_check')},
            'catalyst': {'level': 'unknown', 'reference': '', 'excerpt': ''},
            'risk_assessment': {'level': 'unknown', 'reference': '', 'excerpt': ''}}
    response = {'stocks': [note], 'market_ids': [], 'market_summary': 'test'}
    with pytest.raises(ValueError, match='REFERENCE'):
        compile_report(response, packets, [], session_schedule(now), now, {})
    note['ids'] = ['real']
    report = compile_report(response, packets, [], session_schedule(now), now, {})
    assert report['stocks'][0]['grade']['stars'] is None
    assert '정책 당국 원문' in report['market_summary']
    assert '종목별 공시' in report['market_summary']
    note['catalyst'] = {'level': 'confirmed', 'reference': 'real', 'excerpt': 'fabricated statement'}
    with pytest.raises(ValueError, match='QUOTE'):
        compile_report(response, packets, [], session_schedule(now), now, {})


def test_policy_original_is_not_displaced_by_market_commentary():
    articles = [
        {'kind':'news', 'id':f'news-{i}', 'published_at':f'2026-10-23T1{i}:00:00+00:00'}
        for i in range(6)
    ]
    articles.append({'kind':'policy', 'id':'fed-original', 'published_at':'2026-10-22T18:00:00+00:00'})
    selected = select_market_originals(articles)
    assert selected[0]['id'] == 'fed-original'
    assert len(selected) == 5


def test_expanded_artifact_accepts_nine_pages_but_rejects_over_budget():
    from backend.app.us_briefing import MAX_US_PAGES
    now = datetime(2026, 9, 29, 22, 0, tzinfo=KST)
    a = artifact(now)
    a['pages'] = [f'종목 분석 {i}' for i in range(9)]
    a['content_sha256'] = hashlib.sha256(json.dumps(a['pages'], ensure_ascii=False).encode()).hexdigest()
    assert len(validate_us_artifact(a, now, session_schedule(now))) == 9
    a['pages'] = ['분석'] * (MAX_US_PAGES + 1)
    a['content_sha256'] = hashlib.sha256(json.dumps(a['pages'], ensure_ascii=False).encode()).hexdigest()
    with pytest.raises(ValueError, match='PAGES'):
        validate_us_artifact(a, now, session_schedule(now))


def test_us_stars_use_domestic_formatter(tmp_path):
    from backend.app.korean_research import rating_text
    from backend.app.us_briefing import render_report
    now = datetime(2026, 9, 29, 20, tzinfo=KST)
    row = {'symbol': 'ABC', 'name': '기업', 'action': '관찰', 'conclusion': '확인 사실',
           'impact': '사업 영향', 'risk': '위험', 'invalidation': '철회', 'next_check': '다음 확인',
           'plan': {'reason': '가격 미확인'}, 'grade': {'stars': 3, 'score': 60}}
    report = {'report_type': 'US_RESEARCH_V1', 'date': '2026-09-29',
              'information_cutoff': now.isoformat(), 'generated_at': now.isoformat(),
              'market_summary': '시황', 'stocks': [row],
              'coverage': {'universe_count': 5000, 'original_count': 200, 'candidate_count': 100,
                           'reviewed_count': 20, 'start_date': '2026-09-28'}}
    text = render_report(report, now)
    assert rating_text({'rating': 3, 'score': 60, 'observation_score': True}) in text
    assert '★' not in text and '☆' not in text


def test_historical_recovery_is_dated_and_requires_current_price_check():
    from backend.app.us_briefing import render_report

    earlier = datetime(2026, 9, 30, 23, tzinfo=KST)
    later = earlier + timedelta(days=1)
    report = {'report_type': 'US_RESEARCH_V1', 'date': '2026-09-30', 'recovery': True,
              'information_cutoff': earlier.isoformat(), 'generated_at': later.isoformat(),
              'market_summary': '당시 공개 자료', 'stocks': [],
              'coverage': {'universe_count': 5000, 'original_count': 20, 'candidate_count': 3,
                           'reviewed_count': 3, 'start_date': '2026-09-29'}}
    assert '아직 준비되지 않았습니다' in render_report(report, later)
    text = render_report(report, later, allow_historical=True)
    assert '2026-09-30' in text and '지연 복구' in text and '매수 전 현재가 확인' in text
