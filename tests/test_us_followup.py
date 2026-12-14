from copy import deepcopy

import pytest

from backend.app import us_followup
from backend.app.discord_commands import write_private_json


def stock(symbol, stars=3):
    return {"symbol": symbol, "grade": {"stars": stars}}


def test_followup_contains_only_newly_analyzed_symbols(tmp_path, monkeypatch):
    day = tmp_path / '2026-10-05'
    sent = {'date': day.name, 'generated_at': '2026-10-05T21:50:00+09:00',
            'content_sha256': 'first', 'report': {'date': day.name, 'stocks': [stock('A'), stock('B')],
                                                 'coverage': {'reviewed_count': 2}}}
    write_private_json(day / 'delivery-us-2026-10-05-preopen.json', {'status': 'SENT'})
    write_private_json(day / 'ready.json', sent)
    write_private_json(day / 'preopen-work/ready.json', sent)
    write_private_json(day / 'preopen-work/analysis.json', {
        'all_stocks': [stock('A'), stock('B')]})
    recovered = {'report': {'date': day.name, 'recovery': True, 'testing': False,
                            'stocks': [stock('A')], 'coverage': {'reviewed_count': 3}}}
    work = day / 'recovery-work'
    write_private_json(work / 'analysis.json', {
        'all_stocks': [stock('A'), stock('C'), stock('B')]})
    monkeypatch.setattr(us_followup, 'artifact_for', lambda report: {'report': deepcopy(report)})

    result = us_followup.build_followup(day, work, recovered)
    assert [r['symbol'] for r in result['report']['stocks']] == ['C']
    assert result['report']['followup'] is True
    assert result['report']['followup_new_count'] == 1
    assert recovered['report']['stocks'] == [stock('A')]
    assert us_followup.preopen_analyzed_symbols(day) == {'A', 'B'}

    write_private_json(work / 'analysis.json', {'all_stocks': [stock('A'), stock('B')]})
    recovered['report']['coverage']['reviewed_count'] = 2
    assert us_followup.build_followup(day, work, recovered) is None


def test_followup_refuses_unknown_preopen_analyzed_set(tmp_path):
    day = tmp_path / '2026-10-05'
    write_private_json(day / 'delivery-us-2026-10-05-preopen.json', {'status': 'SENT'})
    write_private_json(day / 'ready.json', {
        'date': day.name, 'report': {'date': day.name, 'coverage': {'reviewed_count': 2}},
        'content_sha256': 'missing'})
    with pytest.raises(ValueError, match='US_PREOPEN_ANALYZED_SET_UNAVAILABLE'):
        us_followup.preopen_analyzed_symbols(day)


def test_followup_can_publish_previously_analyzed_unshared_stock(tmp_path, monkeypatch):
    day = tmp_path / '2026-10-05'
    write_private_json(day / 'delivery-us-2026-10-05-preopen.json', {'status': 'SENT'})
    write_private_json(day / 'ready.json', {
        'date': day.name, 'report': {'date': day.name, 'stocks': [stock('A')],
                                    'coverage': {'reviewed_count': 2, 'analyzed_symbols': ['A', 'B']}}})
    work = day / 'recovery-work'
    write_private_json(work / 'analysis.json', {
        'all_stocks': [stock('A'), stock('B')]})
    monkeypatch.setattr(us_followup, 'artifact_for', lambda report: {'report': report})
    result = us_followup.build_followup(day, work, {
        'report': {'date': day.name, 'recovery': True, 'testing': False,
                   'coverage': {'reviewed_count': 2}, 'stocks': [stock('A')]}})
    assert [r['symbol'] for r in result['report']['stocks']] == ['B']
    assert result['report']['followup_new_count'] == 0
    assert result['report']['followup_prior_count'] == 1


def test_followup_does_not_repeat_sent_supplement(tmp_path, monkeypatch):
    day = tmp_path / '2026-10-05'
    write_private_json(day / 'delivery-us-2026-10-05-preopen.json', {'status': 'SENT'})
    write_private_json(day / 'ready.json', {
        'date': day.name, 'report': {'date': day.name, 'stocks': [stock('A')],
                                    'coverage': {'reviewed_count': 2, 'analyzed_symbols': ['A', 'B']}}})
    write_private_json(day / 'delivery-us-2026-10-05-supplement.json', {'status': 'SENT'})
    write_private_json(day / 'supplement-ready.json', {
        'date': day.name, 'report': {'date': day.name, 'stocks': [stock('B')]}})
    work = day / 'recovery-work'
    write_private_json(work / 'analysis.json', {'all_stocks': [stock('A'), stock('B')]})
    monkeypatch.setattr(us_followup, 'artifact_for', lambda report: {'report': report})
    recovered = {'report': {'date': day.name, 'recovery': True, 'testing': False,
                            'coverage': {'reviewed_count': 2}, 'stocks': [stock('A')]}}
    assert us_followup.build_followup(day, work, recovered) is None
    write_private_json(work / 'analysis.json', {
        'all_stocks': [stock('A'), stock('B'), stock('C')]})
    recovered['report']['coverage']['reviewed_count'] = 3
    assert [r['symbol'] for r in us_followup.build_followup(day, work, recovered)['report']['stocks']] == ['C']


def test_followup_filters_new_and_prior_low_ratings_before_ten_stock_limit(tmp_path, monkeypatch):
    day = tmp_path / '2026-10-05'
    write_private_json(day / 'delivery-us-2026-10-05-preopen.json', {'status': 'SENT'})
    write_private_json(day / 'ready.json', {
        'date': day.name, 'report': {'date': day.name, 'stocks': [stock('A')],
                                    'coverage': {'reviewed_count': 2, 'analyzed_symbols': ['A', 'B']}}})
    rows = [stock('A'), stock('B', 2)] + [stock(f'LOW{i}', 2) for i in range(12)] + [stock('UNRATED', None), stock('THREE', 3)]
    work = day / 'recovery-work'
    write_private_json(work / 'analysis.json', {'all_stocks': rows})
    recovered = {'report': {'date': day.name, 'recovery': True, 'stocks': [],
                            'coverage': {'reviewed_count': len(rows)}}}
    monkeypatch.setattr(us_followup, 'artifact_for', lambda report: {'report': report})
    result = us_followup.build_followup(day, work, recovered)
    assert result['report']['stocks'] == [stock('THREE', 3)]
    assert result['report']['followup_new_count'] == 1 and result['report']['followup_prior_count'] == 0
    rows[-1]['grade']['stars'] = 2
    write_private_json(work / 'analysis.json', {'all_stocks': rows})
    assert us_followup.build_followup(day, work, recovered) is None


def test_followup_uses_sent_catchup_as_baseline(tmp_path, monkeypatch):
    day = tmp_path / '2026-10-05'
    write_private_json(day / 'delivery-us-2026-10-05-preopen-failure.json', {'status': 'SENT'})
    write_private_json(day / 'delivery-us-2026-10-05-catchup.json', {'status': 'SENT'})
    write_private_json(day / 'catchup-ready.json', {
        'date': day.name, 'report': {'date': day.name, 'stocks': [stock('A')],
            'coverage': {'reviewed_count': 2, 'analyzed_symbols': ['A', 'B']}}})
    work = day / 'recovery-work'
    write_private_json(work / 'analysis.json', {'all_stocks': [stock('A'), stock('B', 2), stock('C')]})
    monkeypatch.setattr(us_followup, 'artifact_for', lambda report: {'report': report})
    recovered = {'report': {'date': day.name, 'recovery': True, 'stocks': [stock('A')],
                            'coverage': {'reviewed_count': 3}}}
    assert us_followup.preopen_analyzed_symbols(day) == {'A', 'B'}
    assert us_followup.build_followup(day, work, recovered)['report']['stocks'] == [stock('C')]
