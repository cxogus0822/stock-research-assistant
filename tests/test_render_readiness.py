"""Read-only status verification; synthetic economics never authorize trading."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from scripts import render_readiness as page


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, allow_nan=False), encoding='utf-8')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    now = datetime(2026, 10, 27, 1, tzinfo=timezone.utc)
    root = tmp_path / 'data/research-forward'
    old, new = root / 'cohorts/legacy', root / 'cohorts/prospective-fixture'
    output = tmp_path / 'data/autotrade-development'
    put(root / 'active.json', {'cohort': 'cohorts/legacy'})
    put(root / 'prospective-active.json', {'cohort': 'cohorts/prospective-fixture'})
    protocol = {'sealed_at': '2026-01-01T00:00:00+00:00',
                'first_eligible_session': '2026-01-02', 'candidates': []}
    for directory in (old, new):
        put(directory / 'protocol.json', protocol)
    monkeypatch.setattr(page, 'read_protocol', lambda project, directory: page.read_json(directory / 'protocol.json'))

    def read_plan(project, directory, current):
        if page.read_json(directory / 'plan.seal.json')['sha256'] != sha(directory / 'plan.json'):
            raise ValueError('changed plan')
        return page.read_json(directory / 'plan.json')
    monkeypatch.setattr(page, 'read_plan', read_plan)

    def assess(protocol, report, **kwargs):
        ready = bool(kwargs.get('evaluation_plan')) and report.get('_qualifies', True)
        return {'schema_version': 1, 'live_ready': False, 'ready_for_review': ready,
                'blockers': [] if ready else [{'code': 'TEST_REJECTION', 'message': 'fixture rejection'}],
                'candidates': [{'symbol': 'SOXL', 'evidence_passed': ready}]}
    monkeypatch.setattr(page, 'assess_readiness', assess)

    def report(directory, at, sessions):
        value = dict(protocol_id=directory.name, sealed_at=protocol['sealed_at'],
                     first_eligible_session=protocol['first_eligible_session'],
                     as_of=at.isoformat(), expected_sessions=sessions, rows=[],
                     assessment={'passed': True})
        put(directory / 'latest.json', value)
        put(directory / 'evaluations' / (at.strftime('%Y%m%dT%H%M%S%fZ') + '.json'), value)
        return value

    old_report = report(old, now - timedelta(minutes=5), 23)

    def save_audit(value):
        value['run'] = 'fixture-run'
        put(output / 'runs/fixture-run/result.json', value)
        put(output / 'runs/fixture-run/seal.json', {'result_sha256': sha(output / 'runs/fixture-run/result.json')})
        put(output / 'latest.json', value)

    def build(final=False, qualifies=True):
        at = now - timedelta(minutes=1)
        cutoff = at if final else now + timedelta(days=200)
        plan = dict(fixed_sessions=120, first_eligible_session=protocol['first_eligible_session'],
                    decision_cutoff=cutoff.isoformat(), protocol_sha256=sha(new / 'protocol.json'))
        put(new / 'plan.json', plan)
        put(new / 'plan.seal.json', {'sha256': sha(new / 'plan.json')})
        current = report(new, at, 120 if final else 1)
        current['_qualifies'] = qualifies
        put(new / 'latest.json', current)
        put(new / 'evaluations' / (at.strftime('%Y%m%dT%H%M%S%fZ') + '.json'), current)
        _, evidence = page.verify_evaluation(new, protocol)
        readiness = assess(protocol, current, evaluation_plan=plan)
        if not final:
            readiness['ready_for_review'] = False
        saved = dict(status=('FINAL_REVIEW_CANDIDATE' if qualifies else 'FINAL_NOT_QUALIFIED') if final else 'OBSERVING',
                     cohort=new.name, live_ready=False, evaluated_at=now.isoformat(),
                     evaluation_as_of=current['as_of'], first_eligible_session=plan['first_eligible_session'],
                     decision_cutoff=plan['decision_cutoff'], fixed_sessions=120,
                     expected_sessions=current['expected_sessions'], plan_sha256=sha(new / 'plan.json'),
                     evidence=evidence, readiness=readiness)
        if final:
            put(new / 'decision/result.json', saved)
            put(new / 'decision/seal.json', {'sha256': sha(new / 'decision/result.json')})
        _, old_evidence = page.verify_evaluation(old, protocol)
        audit = dict(status='ASSESSED', live_ready=False, audited_at=now.isoformat(), cohort=old.name,
                     collected_public_snapshots=4, evidence=old_evidence,
                     readiness=assess(protocol, old_report), prospective=saved)
        save_audit(audit)
        return audit

    return SimpleNamespace(project=tmp_path, old=old, new=new, output=output, now=now,
                           build=build, save=save_audit)


def test_intermediate_and_legacy_pass_cannot_qualify(campaign):
    campaign.build()
    before = {p.relative_to(campaign.project): p.read_bytes() for p in campaign.project.rglob('*') if p.is_file()}
    view = page.load_verified_audit(campaign.project, campaign.now)
    assert view['verified'] and view['status'] == 'OBSERVING'
    assert not view['ready_for_review'] and not view['live_ready']
    assert not (campaign.new / 'decision').exists()
    assert before == {p.relative_to(campaign.project): p.read_bytes() for p in campaign.project.rglob('*') if p.is_file()}


def test_valid_final_only_qualifies_for_review(campaign):
    campaign.build(final=True)
    view = page.load_verified_audit(campaign.project, campaign.now)
    assert view['verified'] and view['ready_for_review']
    assert view['status'] == 'FINAL_REVIEW_CANDIDATE'
    assert view['live_ready'] is False


def test_final_rejection_stays_rejected(campaign):
    campaign.build(final=True, qualifies=False)
    view = page.load_verified_audit(campaign.project, campaign.now)
    assert view['verified'] and not view['ready_for_review']
    assert view['status'] == 'FINAL_NOT_QUALIFIED'


@pytest.mark.parametrize('raw', [b'{', b'[]', b'{"x":NaN}', b'{"x":1e999}'])
def test_malformed_audit_is_never_green(campaign, raw):
    campaign.build(final=True)
    (campaign.output / 'latest.json').write_bytes(raw)
    view = page.load_verified_audit(campaign.project, campaign.now)
    assert view['status'] == 'INVALID' and not view['ready_for_review']


@pytest.mark.parametrize('age', [timedelta(hours=73), timedelta(seconds=-1)])
def test_stale_or_future_audit_is_not_current(campaign, age):
    audit = campaign.build(final=True)
    audit['audited_at'] = (campaign.now - age).isoformat()
    campaign.save(audit)
    view = page.load_verified_audit(campaign.project, campaign.now)
    assert view['status'] == 'STALE' and not view['ready_for_review']


@pytest.mark.parametrize('target', ['audit_seal', 'decision_seal', 'decision', 'plan', 'source'])
def test_current_sealed_sources_are_required(campaign, target):
    campaign.build(final=True)
    paths = {'audit_seal': campaign.output / 'runs/fixture-run/seal.json',
             'decision_seal': campaign.new / 'decision/seal.json',
             'decision': campaign.new / 'decision/result.json',
             'plan': campaign.new / 'plan.json', 'source': campaign.old / 'latest.json'}
    paths[target].write_text('{}', encoding='utf-8')
    view = page.load_verified_audit(campaign.project, campaign.now)
    assert view['status'] == 'INVALID' and not view['ready_for_review']


def test_missing_seal_rejected(campaign):
    campaign.build(final=True)
    (campaign.output / 'runs/fixture-run/seal.json').unlink()
    assert page.load_verified_audit(campaign.project, campaign.now)['status'] == 'INVALID'


def test_current_code_verification_failure_blocks(campaign, monkeypatch):
    campaign.build(final=True)

    def changed(*args):
        raise ValueError('STRATEGY_CODE_CHANGED_NEW_COHORT_REQUIRED')
    monkeypatch.setattr(page, 'read_protocol', changed)
    view = page.load_verified_audit(campaign.project, campaign.now)
    assert view['status'] == 'INVALID' and not view['ready_for_review']


def test_forged_intermediate_ready_is_rejected(campaign):
    audit = campaign.build()
    audit['prospective']['readiness']['ready_for_review'] = True
    campaign.save(audit)
    assert page.load_verified_audit(campaign.project, campaign.now)['status'] == 'INVALID'


def test_fresh_failure_replaces_old_success(campaign):
    campaign.build(final=True)
    campaign.save(dict(status='FAILED', live_ready=False, audited_at=campaign.now.isoformat()))
    view = page.load_verified_audit(campaign.project, campaign.now)
    assert view['verified'] and view['status'] == 'FAILED' and not view['ready_for_review']


def test_missing_audit_is_not_success(tmp_path):
    assert page.load_verified_audit(tmp_path)['status'] == 'MISSING'


@pytest.mark.parametrize('value', [True, float('nan'), float('inf'), float('-inf')])
def test_invalid_numeric_display(value):
    assert page.num(value) == '확인 전'
    assert page.percent(value) == '—'
    assert page.dollars(value) == '—'
    assert page.tone(value) == ''


def test_operations_snapshot_separate_from_codex_pause(campaign):
    put(campaign.project / 'data/autotrade-development/operations/20261027.json',
        {'observed_at': campaign.now.isoformat(), 'services': {'stock-assistant-research.timer':
         {'ActiveState': 'active', 'SubState': 'waiting', 'NextElapseUSecRealtime': 'saved next run'}}})
    text = page.operations_notice(campaign.project)
    assert '예약 활성' in text and '저장된 운영 점검 시점' in text
    assert '현재 서비스를 조회하거나 켜지 않아요' in text
    put(campaign.project / 'data/research-forward/engineering.json', {'automation': {'status': 'PAUSED'}})
    assert page.operations_notice(campaign.project) == text


def test_html_legacy_pass_is_diagnostic_and_output_is_explicit(campaign, monkeypatch, tmp_path):
    campaign.build()
    old = page.read_json(campaign.old / 'latest.json')
    old['rows'] = [{'symbol': 'SOXL', 'sessions': 23, 'assessment': {'passed': True},
                    'result': {'net_pnl': 50, 'return_pct': 5, 'trade_count': 40}}]
    put(campaign.old / 'latest.json', old)
    monkeypatch.setattr(page, 'PROJECT', campaign.project)
    view = page.load_verified_audit(campaign.project, campaign.now)
    monkeypatch.setattr(page, 'load_verified_audit', lambda project: view)
    output = tmp_path / 'chosen/readiness.html'
    page.main(['--output', str(output)])
    text = output.read_text(encoding='utf-8')
    assert '이전 기간 진단 자료' in text and '$50.00' in text
    assert 'badge review' not in text
    assert not (campaign.project.parent / 'automation-readiness.html').exists()


def test_default_output_stays_in_repository(campaign, monkeypatch):
    campaign.build()
    monkeypatch.setattr(page, 'PROJECT', campaign.project)
    view = page.load_verified_audit(campaign.project, campaign.now)
    monkeypatch.setattr(page, 'load_verified_audit', lambda project: view)
    page.main([])
    assert (campaign.project / 'frontend/public/research/readiness.html').exists()
    assert not (campaign.project.parent / 'automation-readiness.html').exists()


def test_malformed_legacy_structure_renders_warning(campaign, monkeypatch):
    campaign.build()
    put(campaign.old / 'latest.json', {'rows': [None, {'symbol': 'SOXL', 'sessions': 23,
        'result': ['bad'], 'stress': 'bad', 'assessment': ['bad']}],
        'gates': {'min_sessions': 'bad', 'min_trades': 'bad'}})
    monkeypatch.setattr(page, 'PROJECT', campaign.project)
    view = page.load_verified_audit(campaign.project, campaign.now)
    monkeypatch.setattr(page, 'load_verified_audit', lambda project: view)
    page.main([])
    text = (campaign.project / 'frontend/public/research/readiness.html').read_text(encoding='utf-8')
    assert '연구 기록 재검증 필요' in text and 'badge review' not in text

