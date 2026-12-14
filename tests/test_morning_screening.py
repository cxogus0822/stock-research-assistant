import json
from copy import deepcopy

import pytest

from backend.app.discord_commands import read_json
from backend.app.morning_screening import (
    batches,
    screen_all,
    select_audited,
    validate_final_decisions,
    validate_ranking,
    validate_reviews,
)
from tests.test_korean_scoring import financials

UNIVERSE = {'stocks': [{'code': '123456', 'name': '가상기업', 'market': 'KOSDAQ'}]}
TEST_CONTRACT = '시험 계약을 확정했으며 대금은 전액 선지급되어 미수금 위험이 제한된다.'


def assessment_fields(receipt):
    return {
        'catalyst_assessment': {
            'level': 'confirmed', 'reference': receipt,
            'excerpt': '시험 계약을 확정했으며', 'reason': '시험용 확정 계약 원문'},
        'risk_assessment': {
            'level': 'limited', 'reference': receipt,
            'excerpt': '대금은 전액 선지급되어 미수금 위험이 제한된다.',
            'reason': '시험용 선지급 조건으로 미수금 위험 제한'},
    }


def article(index=0):
    return {'id': f'news-{index}', 'kind': 'news', 'title': '가상기업 계약', 'publisher': '시험출처',
            'published_at': '2026-09-29T13:00:00+09:00', 'text': '앞부분 ' + '내용 ' * 200 + '끝의 중요 악재',
            'status': 'ORIGINAL_FETCHED', 'company_codes': ['123456']}


def review(source_id='news-0'):
    return {'source_id': source_id, 'decision': 'CANDIDATE', 'companies': [{'code': '123456', 'name': '가상기업'}],
            'reason': '계약 원문 검토 필요'}


def record():
    return {'source_id': 'news-0', 'title': '계약', 'companies': UNIVERSE['stocks']}


def test_batches_keep_tail_and_fail_instead_of_truncating_oversize():
    records = [{'text': 'x' * 20, 'id': i} for i in range(181)]
    result = batches(records, max_items=60, max_chars=5000)
    assert [r for group in result for r in group] == records
    assert len(result) == 4
    with pytest.raises(ValueError, match='TOO_LARGE'):
        batches([{'text': 'x' * 6000}], max_chars=5000)


@pytest.mark.parametrize('change', ['missing', 'duplicate', 'wrong_name', 'wrong_code', 'no_reason'])
def test_screen_cannot_silently_drop_sources_or_mix_company_identity(change):
    response = {'reviews': [review()]}
    if change == 'missing':
        response['reviews'] = []
    elif change == 'duplicate':
        response['reviews'] *= 2
    elif change == 'wrong_name':
        response['reviews'][0]['companies'][0]['name'] = '다른기업'
    elif change == 'wrong_code':
        response['reviews'][0]['companies'][0]['code'] = '999999'
    else:
        response['reviews'][0]['reason'] = ''
    with pytest.raises(ValueError):
        validate_reviews(response, [record()])


@pytest.mark.asyncio
async def test_all_181_articles_full_bodies_reach_ai_and_each_gets_decision(tmp_path):
    seen = []
    async def analyze(prompt, schema, **kwargs):
        rows = json.loads(prompt.split('\n', 1)[1])
        assert all(r['text'].endswith('끝의 중요 악재') for r in rows)
        seen.extend(r['source_id'] for r in rows)
        return {'reviews': [review(r['source_id']) for r in rows]}
    articles = [article(i) for i in range(181)]
    reviews, records = await screen_all([], articles, UNIVERSE, tmp_path, analyze=analyze)
    assert len(reviews) == len(records) == len(set(seen)) == 181
    coverage = read_json(tmp_path / 'screening-coverage.json')
    assert coverage['status'] == 'COMPLETE' and coverage['omitted_sources'] == 0
    assert coverage['reviewed_sources'] == 181


@pytest.mark.asyncio
async def test_incomplete_response_repaired_once_then_blocks_publication(tmp_path):
    calls = []
    async def analyze(*args, **kwargs):
        calls.append(1)
        return {'reviews': []}
    with pytest.raises(ValueError, match='REPAIR_FAILED'):
        await screen_all([], [article()], UNIVERSE, tmp_path, analyze=analyze)
    assert len(calls) == 2
    assert read_json(tmp_path / 'screening-coverage.json')['status'] == 'INCOMPLETE'


@pytest.mark.asyncio
async def test_every_candidate_gets_reason_without_the_old_twenty_company_cap(tmp_path):
    records, reviews = [], []
    for i in range(23):
        company = {'code': f'{i:06d}', 'name': f'회사{i}'}
        records.append({'source_id': f'news-{i}', 'title': '계약', 'companies': [company]})
        reviews.append({**review(f'news-{i}'), 'companies': [company]})
    async def analyze(prompt, schema, **kwargs):
        group = json.loads(prompt.split('\n', 1)[1])
        return {'candidates': [{'code': r['code'], 'name': r['name'], 'decision': 'REVIEW',
                                 'priority': 70, 'reason': '확정 계약 규모 검토'} for r in group]}
    result = await select_audited(reviews, records, tmp_path, analyze=analyze)
    assert len(result['codes']) == 23 and result['deferred_count'] == 0
    assert len(result['candidates']) == 23
    assert all(r['reason'] for r in result['candidates'])
    assert all(r['stage'] == 'DETAIL_REVIEW' for r in result['candidates'])
    with pytest.raises(ValueError, match='COVERAGE'):
        validate_ranking({'candidates': []}, [{'code': '123456', 'name': '가상기업'}])


def test_final_selection_and_exclusions_must_partition_all_input_companies():
    universe = {'stocks': [{'code': '123456', 'name': '가상기업'}, {'code': '654321', 'name': '다른기업'}]}
    packets = [{'code': s['code'], 'originals': [], 'news_originals': []} for s in universe['stocks']]
    response = {'stocks': [{'code': '123456', 'name': '가상기업'}],
                'excluded': [{'code': '654321', 'name': '다른기업', 'reason': '원문 부족', 'receipts': [], 'news_ids': []}]}
    assert len(validate_final_decisions(response, packets, universe)) == 2
    for change in ('missing', 'duplicate', 'mismatch', 'fake_ref'):
        bad = deepcopy(response)
        if change == 'missing':
            bad['excluded'] = []
        elif change == 'duplicate':
            bad['stocks'].append(bad['excluded'][0])
        elif change == 'mismatch':
            bad['excluded'][0]['name'] = '가상기업'
        else:
            bad['excluded'][0]['receipts'] = ['nonexistent']
        with pytest.raises(ValueError):
            validate_final_decisions(bad, packets, universe)


@pytest.mark.asyncio
async def test_resume_reuses_only_identical_inputs_and_revalidates_every_result(tmp_path):
    calls = []
    async def analyze(prompt, schema, **kwargs):
        calls.append(prompt)
        return {'reviews': [review()]}
    await screen_all([], [article()], UNIVERSE, tmp_path, analyze=analyze)
    await screen_all([], [article()], UNIVERSE, tmp_path, analyze=analyze)
    assert len(calls) == 1
    changed = article()
    changed['text'] += ' 정정: 계약 취소'
    await screen_all([], [changed], UNIVERSE, tmp_path, analyze=analyze)
    assert len(calls) == 2


async def test_failed_batch_does_not_cancel_other_batches_or_repeat_their_cost(tmp_path):
    import asyncio
    calls = []
    failing = [True]

    async def analyze(prompt, schema, **kwargs):
        rows = json.loads(prompt.split('\n', 1)[1])
        calls.append(rows[0]['source_id'])
        if rows[0]['source_id'] == 'news-0' and failing[0]:
            raise ValueError('AI_NETWORK_ERROR')
        await asyncio.sleep(0.01)
        return {'reviews': [review(r['source_id']) for r in rows]}

    articles = [article(i) for i in range(61)]
    with pytest.raises(ValueError, match='AI_NETWORK_ERROR'):
        await screen_all([], articles, UNIVERSE, tmp_path, analyze=analyze)
    assert (tmp_path / 'screening-001-cache.json').exists()
    assert read_json(tmp_path / 'screening-coverage.json')['status'] == 'INCOMPLETE'
    failing[0] = False
    result, _ = await screen_all([], articles, UNIVERSE, tmp_path, analyze=analyze)
    assert len(result) == 61 and calls.count('news-60') == 1 and calls.count('news-0') == 2


def test_short_company_names_are_not_discarded_or_matched_inside_other_words():
    from backend.app.korean_news import company_mentions
    universe = {'stocks': [{'code': '123456', 'name': 'LG'}, {'code': '654321', 'name': '한화'}]}
    assert company_mentions({'title': 'LG, 한화 공급계약', 'text': ''}, universe) == ['123456', '654321']
    assert company_mentions({'title': 'ALGorithm 무한화학', 'text': ''}, universe) == []


def test_excluded_and_unfinished_candidate_lookup_explains_different_reasons():
    from backend.app.korean_research import render_research_report
    bundle = {'schema_version': 2, 'decision_at': '2026-09-30T08:10:00+09:00', 'universe_size': 3,
              'stocks': [{'code': '123456', 'name': '본문기업', 'market': 'KOSDAQ', 'bars': []}],
              'screening_decisions': [
                  {'code': '654321', 'name': '제외기업', 'stage': 'DETAIL_EXCLUDED', 'reason': '계약 해지 확인'},
                  {'code': '111111', 'name': '대기기업', 'stage': 'DEFERRED_CAPACITY', 'reason': '수주 규모 확인 필요'}]}
    stored = {'research_input': bundle}
    assert '계약 해지 확인' in render_research_report(stored, today='2026-09-30', code='654321')
    assert '상세 분석 미완료' in render_research_report(stored, today='2026-09-30', code='111111')


@pytest.mark.asyncio
@pytest.mark.parametrize("exclude_all", [False, True])
async def test_preparation_publishes_only_after_all_candidate_decisions(tmp_path, monkeypatch, exclude_all):
    from datetime import datetime

    import backend.app.morning_briefing as morning
    from backend.app.korean_research import KST

    now = datetime(2026, 9, 30, 8, 10, tzinfo=KST)
    monkeypatch.setattr(morning, 'now_kst', lambda: now)
    source = {'code': '123456', 'name': '가상기업', 'market': 'KOSDAQ', 'title': '새로운 사업',
              'rcept_no': '20260929000001', 'published_at': '2026-09-29T13:00:00+09:00'}
    finance = financials()
    packet = {'code': '123456', 'financials': finance['accounts'], 'financial_period': finance['period'],
              'originals': [{**source,
              'captured_at': '2026-09-29T14:00:00+09:00', 'text': TEST_CONTRACT, 'archive_sha256': 'test',
              'url': 'https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260929000001'}]}
    async def calendar(day):
        return {'today': {'date': '2026-09-30', 'integrated': {'regularMarket': True}},
                'previousBusinessDay': {'date': '2026-09-29'}}
    async def universe():
        return UNIVERSE
    async def discovery(*args, **kwargs):
        return {'all_filings': [source]}
    async def news(*args, **kwargs):
        return {'articles': [], 'limitations': '시험', 'sources': [], 'omitted_due_to_limit': 0}
    async def originals(root, scan, codes, cutoff, directory):
        assert scan['screening_receipts'] == ['20260929000001']
        return [deepcopy(packet)]
    async def prices(*args):
        return {'universe_size': 1, 'all_rows': [{'code': '123456', 'metrics': None, 'entry_plan': {}}],
                'research_input': {'stocks': [{**UNIVERSE['stocks'][0], 'bars': [], 'price_verified': False}]}}
    async def ai(prompt, schema, **kwargs):
        if 'reviews' in schema['properties']:
            return {'reviews': [review('dart-20260929000001')]}
        if 'candidates' in schema['properties']:
            return {'candidates': [{'code': '123456', 'name': '가상기업', 'priority': 70,
                                    'decision': 'REVIEW', 'reason': '사업 확인'}]}
        if exclude_all:
            return {'stocks': [], 'excluded': [{'code': '123456', 'name': '가상기업',
                    'reason': '가격 확인 부족으로 보류', 'receipts': ['20260929000001'], 'news_ids': []}],
                    'market_summary': '시장 자료 없음', 'market_news_ids': []}
        return {'stocks': [{'code': '123456', 'name': '가상기업', 'receipts': ['20260929000001'], 'news_ids': [],
                **assessment_fields('20260929000001'),
                'action': '관찰', 'conclusion': '계약 검토', 'facts': [TEST_CONTRACT], 'impact': '매출 가능성',
                'priced_in': '미확인', 'risk': '사업 실패 위험', 'next_check': '계약 이행', 'invalidation': '계약 해지',
                'financial_read': '가상 상반기 흑자 성장·영업현금흐름 확인'}],
                'excluded': [], 'market_summary': '시장 자료 없음', 'market_news_ids': []}
    async def screen(*args):
        return await screen_all(*args, analyze=ai)
    async def select(*args):
        return await select_audited(*args, analyze=ai)
    for name, function in {'market_calendar': calendar, 'collect_universe': universe, 'collect_discovery': discovery,
                           'collect_news': news, 'enrich_originals': originals, 'prepare': prices,
                           'analyze_json': ai, 'screen_all': screen, 'select_audited': select}.items():
        monkeypatch.setattr(morning, name, function)
    result = await morning.prepare_morning(tmp_path, tmp_path, testing=True)
    assert result['status'] == 'READY'
    if exclude_all:
        from backend.app.discord_commands import CommandService, write_private_json
        service = object.__new__(CommandService)
        service.directory = tmp_path
        write_private_json(tmp_path / 'briefing.json', result['report'])
        assert result['report']['report_type'] == 'SCREENING_ONLY'
        assert '종목이 없습니다' in service.briefing_text(now)
        assert '가격 확인 부족' in service.briefing_text(now, code='123456')
    else:
        assert result['report']['all_rows'][0]['analysis']
        assert result['report']['all_rows'][0]['rating'] == 3
    decisions = read_json(tmp_path / 'candidate-decisions.json')['candidates']
    assert decisions[0]['stage'] == ('DETAIL_EXCLUDED' if exclude_all else 'BRIEFING')
    assert read_json(tmp_path / 'screening-coverage.json')['omitted_sources'] == 0
    async def forbidden(*args, **kwargs):
        raise AssertionError('Completed collection, selection and analysis must not rerun')
    for name in ('market_calendar', 'collect_universe', 'collect_discovery', 'collect_news',
                 'enrich_originals', 'prepare', 'screen_all', 'select_audited', 'analyze_json'):
        monkeypatch.setattr(morning, name, forbidden)
    resumed = await morning.prepare_morning(tmp_path, tmp_path, testing=True)
    assert resumed['status'] == 'READY'
    assert read_json(tmp_path / 'analysis-coverage.json')['reused_batches'] == 1


def test_market_wide_risk_does_not_require_inventing_a_korean_company():
    macro = {**review(), 'decision': 'RISK', 'companies': [], 'reason': '홍수로 해외 공장 가동 중단, 국내 기업 피해 미확인'}
    assert validate_reviews({'reviews': [macro]}, [record()]) == [macro]
    with pytest.raises(ValueError, match='COMPANY_REQUIRED'):
        validate_reviews({'reviews': [{**macro, 'decision': 'CANDIDATE'}]}, [record()])


@pytest.mark.asyncio
async def test_all_71_detailed_candidates_are_analyzed_before_top_ten(tmp_path, monkeypatch):
    from datetime import datetime

    import backend.app.morning_briefing as morning
    from backend.app.korean_research import KST

    monkeypatch.setattr(morning, 'now_kst', lambda: datetime(2026, 9, 30, 8, 20, tzinfo=KST))
    universe = {'stocks': [{'code': f'{i:06d}', 'name': f'가상기업{i}', 'market': 'KOSDAQ'} for i in range(71)]}
    packets = []
    for i, company in enumerate(universe['stocks']):
        receipt = str(20260929000001 + i)
        finance = financials()
        packets.append({**company, 'financials': finance['accounts'], 'financial_period': finance['period'],
                       'originals': [{
            'rcept_no': receipt, 'title': '시험 계약', 'url': 'https://dart.fss.or.kr/dsaf001/main.do?rcpNo=' + receipt,
            'published_at': '2026-09-29T13:00:00+09:00', 'captured_at': '2026-09-29T14:00:00+09:00',
            'archive_sha256': 'test', 'text': TEST_CONTRACT}]})
    prices = {'universe_size': 71, 'research_input': {'stocks': [{**s, 'bars': []} for s in universe['stocks']]}}
    seen = []
    async def analyze(prompt, schema, **kwargs):
        data = json.loads(prompt.split('\n', 1)[1])
        assert len(data['companies']) <= 8
        notes = []
        for c in data['companies']:
            seen.append(c['code'])
            notes.append({'code': c['code'], 'name': c['name'], 'receipts': [c['originals'][0]['rcept_no']],
                          **assessment_fields(c['originals'][0]['rcept_no']),
                          'news_ids': [], 'action': '관찰', 'conclusion': '계약 이행 검토', 'facts': [TEST_CONTRACT],
                          'impact': '매출 기회', 'priced_in': '미확인', 'risk': '해지 위험', 'next_check': '이행 확인',
                          'invalidation': '계약 해지', 'financial_read': '가상 상반기 흑자 성장·영업현금흐름 확인'})
        return {'stocks': notes, 'excluded': [], 'market_summary': '자료 없음', 'market_news_ids': []}
    monkeypatch.setattr(morning, 'analyze_json', analyze)
    response, report = await morning.analyze_all_candidates(packets, prices, universe, tmp_path,
        cutoff='2026-09-30T08:10:00+09:00', summary='71개 시험')
    assert len(seen) == len(set(seen)) == len(response['stocks']) == len(report['all_rows']) == 71
    assert len(report['observations']) == 10
    assert all(row['rating'] == 3 for row in report['all_rows'])
    coverage = read_json(tmp_path / 'analysis-coverage.json')
    assert coverage['status'] == 'COMPLETE' and coverage['omitted_candidates'] == 0
    assert coverage['batches'] == 9
    # Interrupted run retains all completed groups; only a missing group is requested again.
    (tmp_path / 'analysis-008.json').unlink()
    seen.clear()
    response, report = await morning.analyze_all_candidates(packets, prices, universe, tmp_path,
        cutoff='2026-09-30T08:10:00+09:00', summary='71개 재개')
    assert len(seen) == 7 and len(response['stocks']) == 71
    assert read_json(tmp_path / 'analysis-coverage.json')['reused_batches'] == 8
    # An input revision invalidates its own group, even if codes are identical.
    packets[0]['originals'][0]['text'] += ' 계약 해지 정정'
    seen.clear()
    await morning.analyze_all_candidates(packets, prices, universe, tmp_path,
        cutoff='2026-09-30T08:10:00+09:00', summary='71개 정정')
    assert len(seen) == 8 and '000000' in seen
