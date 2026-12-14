"""Render a Korean status snapshot; absent evidence must never look like success."""
import argparse
import hashlib
import html
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.forward_validation import read_protocol
from backend.app.prospective_research import active_directory as prospective_directory
from backend.app.prospective_research import read_plan
from backend.app.research_readiness import assess_readiness
from scripts.audit_autotrade import active_directory, read_json, verify_evaluation

PROJECT = Path(__file__).resolve().parents[1]
MAX_AUDIT_AGE = timedelta(hours=72)


def _utc(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timezone required')
    return parsed.astimezone(timezone.utc)


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_verified_audit(project, now=None):
    """Read-only validation; never collect, evaluate, or publish a decision."""
    project = Path(project).resolve()
    now = now or datetime.now(timezone.utc)
    output = project / 'data/autotrade-development'
    view = dict(verified=False, ready_for_review=False, live_ready=False,
                status='MISSING', stage='검증 기록 확인 필요',
                explanation='봉인된 최신 연구 점검 기록이 없어 통과 여부를 표시하지 않아요.',
                audit={}, prospective={}, readiness={})
    if not (output / 'latest.json').exists():
        return view
    try:
        audit = read_json(output / 'latest.json')
        run = audit['run']
        if not isinstance(run, str) or Path(run).name != run or run in {'', '.', '..'}:
            raise ValueError('invalid run')
        archive = (output / 'runs' / run).resolve()
        if archive.parent != (output / 'runs').resolve():
            raise ValueError('invalid run path')
        raw = (output / 'latest.json').read_bytes()
        if ((archive / 'result.json').read_bytes() != raw
                or read_json(archive / 'seal.json')['result_sha256'] != hashlib.sha256(raw).hexdigest()
                or audit.get('live_ready') is not False):
            raise ValueError('audit seal mismatch')
        age = now - _utc(audit['audited_at'])
        if age < timedelta(0) or age > MAX_AUDIT_AGE:
            return dict(view, status='STALE', stage='최신 점검 필요',
                        explanation='점검 기록이 72시간보다 오래됐거나 미래 시각이에요. 현재 통과 상태로 표시하지 않아요.')
        if audit['status'] == 'FAILED':
            return dict(view, verified=True, status='FAILED', audit=audit,
                        stage='최근 연구 점검 실패', explanation='최신 점검이 실패했어요. 이전 성공 기록으로 대체하지 않아요.')
        if audit['status'] != 'ASSESSED':
            raise ValueError('invalid audit status')
        root = project / 'data/research-forward'
        baseline = active_directory(root)
        protocol = read_protocol(project, baseline)
        report, evidence = verify_evaluation(baseline, protocol)
        if (audit['cohort'] != baseline.name or audit['evidence'] != evidence
                or audit['readiness'] != assess_readiness(protocol, report)
                or _utc(report['as_of']) > _utc(audit['audited_at'])):
            raise ValueError('baseline audit mismatch')
        saved = audit['prospective']
        if not isinstance(saved, dict) or saved.get('live_ready') is not False:
            raise ValueError('invalid prospective result')
        directory = prospective_directory(root)
        if directory is None:
            if saved.get('status') != 'NOT_REGISTERED':
                raise ValueError('missing campaign')
            return dict(view, verified=True, status='NOT_REGISTERED', audit=audit,
                        stage='미래 기간 평가 등록 대기',
                        explanation='이전 기간의 손익은 진단 자료예요. 평가 종료일을 미리 정한 별도 미래 기간이 필요해요.')
        protocol = read_protocol(project, directory)
        plan = read_plan(project, directory, protocol)
        if (saved.get('cohort') != directory.name
                or saved.get('first_eligible_session') != plan['first_eligible_session']
                or saved.get('decision_cutoff') != plan['decision_cutoff']):
            raise ValueError('campaign identity mismatch')
        status = saved.get('status')
        if status == 'AWAITING_COLLECTION':
            if (directory / 'latest.json').exists() or (directory / 'decision').exists():
                raise ValueError('stale waiting result')
            return dict(view, verified=True, status=status, audit=audit, prospective=saved,
                        stage='고정된 미래 기간 관찰 대기',
                        explanation='120거래일을 모두 관찰한 뒤 한 번만 최종 평가해요. 아직 수익성을 확인하지 않았어요.')
        final = status in {'FINAL_REVIEW_CANDIDATE', 'FINAL_NOT_QUALIFIED'}
        if not final and status != 'OBSERVING':
            raise ValueError('invalid campaign status')
        if saved.get('plan_sha256') != _hash(directory / 'plan.json'):
            raise ValueError('plan hash mismatch')
        if final:
            decision = directory / 'decision/result.json'
            if (read_json(decision) != saved
                    or read_json(decision.parent / 'seal.json')['sha256'] != _hash(decision)
                    or _utc(audit['audited_at']) < _utc(plan['decision_cutoff'])):
                raise ValueError('final decision mismatch')
            name = _utc(plan['decision_cutoff']).strftime('%Y%m%dT%H%M%S%fZ') + '.json'
            report, evidence = verify_evaluation(directory, protocol, evaluation_path=directory / 'evaluations' / name)
        else:
            if (directory / 'decision').exists():
                raise ValueError('stale intermediate result')
            report, evidence = verify_evaluation(directory, protocol)
        expected = assess_readiness(protocol, report, evaluation_plan=plan,
                                    protocol_file_sha256=plan['protocol_sha256'])
        if not final:
            expected['ready_for_review'] = False
        if (saved.get('evidence') != evidence or saved.get('readiness') != expected
                or saved.get('evaluation_as_of') != report['as_of']
                or saved.get('expected_sessions') != report['expected_sessions']
                or saved.get('fixed_sessions') != plan['fixed_sessions']
                or _utc(report['as_of']) > _utc(saved['evaluated_at'])
                or _utc(saved['evaluated_at']) > _utc(audit['audited_at'])):
            raise ValueError('campaign evidence mismatch')
        if final and (report['as_of'] != plan['decision_cutoff']
                      or report['expected_sessions'] != plan['fixed_sessions']
                      or status != ('FINAL_REVIEW_CANDIDATE' if expected['ready_for_review'] else 'FINAL_NOT_QUALIFIED')):
            raise ValueError('single final decision mismatch')
        ready = final and expected['ready_for_review'] is True and not expected['blockers']
        return dict(view, verified=True, status=status, audit=audit, prospective=saved,
                    readiness=expected, ready_for_review=ready,
                    stage='추가 검토 후보 있음' if ready else '최종 평가 기준 미달' if final else '고정된 미래 기간 관찰 중',
                    explanation='봉인된 단일 최종 평가에서 연구 기준을 충족했어요. 실시간 모의 운용과 별도 운영 검토가 필요해요.' if ready else
                    '120거래일 최종 평가에서 기준을 충족하지 못했어요. 자동 연장·재시작은 하지 않아요.' if final else
                    '중간 결과는 관찰 기록이에요. 사전등록한 120거래일이 끝나기 전에는 채택 후보로 표시하지 않아요.')
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return dict(view, status='INVALID', stage='연구 기록 재검증 필요',
                    explanation='최신 기록·봉인·현재 고정 코드·평가 자료가 일치하는지 확인하지 못했어요. 통과로 표시하지 않아요.')


def audit_notice(view):
    audit, saved = view['audit'], view['prospective']
    blockers = [b.get('message', b.get('code', '확인 필요')) for b in view['readiness'].get('blockers', [])]
    return f'''<section class="box"><span class="eyebrow">봉인과 현재 코드 확인 · 실거래 승인 아님</span>
<h2>{esc(view['stage'])}</h2><p>{esc(view['explanation'])}</p>
<p>연구 점검 시각: {esc(time_ko(audit.get('audited_at')))} · 이번 실행의 공개 시세 저장: {esc(num(audit.get('collected_public_snapshots'), '건'))}</p>
<p>새 기간 시작: {esc(saved.get('first_eligible_session') or '확인 전')} · 단일 최종 평가: {esc(time_ko(saved.get('decision_cutoff')))}</p>
{listing(blockers, '중간 손익이나 이전 기간의 통과 표시는 최종 판단을 대신하지 않아요.')}
<p class="small-note">공개 시세 수집·검증과 과거 Codex 후속 작업 예약은 별개예요. 자동 수집은 AI가 코드를 계속 개발하거나 실제 주문을 실행한다는 뜻이 아니에요.</p></section>'''


def operations_notice(project):
    files = sorted((Path(project) / 'data/autotrade-development/operations').glob('*.json'))
    if not files:
        return '<section class="box"><h2>공개 시세 자동 수집 예약</h2><p>서비스 점검 기록이 없어요. 현재 활성 여부를 추정하지 않아요.</p></section>'
    try:
        record = read_json(files[-1])
        observed = _utc(record['observed_at'])
        timer = record['services']['stock-assistant-research.timer']
        enabled = timer.get('ActiveState') == 'active' and timer.get('SubState') == 'waiting'
        state = '예약 활성·다음 실행 대기로 기록됨' if enabled else '예약 상태 확인 필요'
        return f'''<section class="box"><h2>공개 시세 자동 수집 예약</h2><p>{esc(state)}</p>
<p>서비스 점검 시각: {esc(time_ko(observed.isoformat()))} · 당시 다음 실행: {esc(timer.get('NextElapseUSecRealtime') or '기록 없음')}</p>
<p class="small-note">저장된 운영 점검 시점의 상태예요. 이 페이지는 현재 서비스를 조회하거나 켜지 않아요. 컴퓨터가 꺼진 동안 실시간 자료는 수집되지 않아요.</p></section>'''
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return '<section class="box"><h2>공개 시세 자동 수집 예약</h2><p>저장된 서비스 점검 기록을 확인하지 못했어요.</p></section>'


def esc(value):
    return html.escape(str(value), quote=True)


def read_optional(path, issues):
    if not path.exists():
        return None
    try:
        value = read_json(path)
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value
    except (ValueError, OSError):
        issues.append(f"{path.name}의 상태 기록을 읽지 못했어요. 다시 점검해야 해요.")
        return None


def time_ko(value):
    if not value:
        return "기록 없음"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return str(value) + " · 시간대 기록 없음"
        return parsed.astimezone(ZoneInfo("Asia/Seoul")).strftime("%Y.%m.%d %H:%M 한국")
    except (ValueError, AttributeError):
        return str(value)


def num(value, suffix="", decimals=0):
    if type(value) not in (int, float) or not math.isfinite(value):
        return "확인 전"
    return f"{value:,.{decimals}f}{suffix}"


def percent(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return "—"
    return f"{value:+.2f}%" if value else "0.00%"


def dollars(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return "—"
    return f"{'−' if value < 0 else ''}${abs(value):,.2f}"


def listing(values, empty):
    items = [str(x) for x in values or []]
    return "<ul>" + "".join(f"<li>{esc(x)}</li>" for x in items) + "</ul>" if items else f"<p class='muted'>{esc(empty)}</p>"


def tone(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return ""
    return "positive" if isinstance(value, (int, float)) and value > 0 else "negative" if isinstance(value, (int, float)) and value < 0 else ""


def block_label(value):
    if value == "PAPER_START_REQUIRED":
        return "모의매매 시작 및 매수 재개 대기"
    if not value:
        return "저장된 제한 사유 없음"
    text = str(value)
    if "AUTH_HTTP_403" in text:
        return "인증 거절(403) · 허용 IP 등 확인 필요"
    if "WEBSOCKET_DISCONNECTED" in text:
        return "토스 시세 연결 끊김"
    return {"STALE_DATA": "최신 시세 확인 필요", "STALE_MARKET_DATA": "최신 시세 확인 필요",
            "API_ERROR": "API 응답 오류 기록", "MARKET_CLOSED": "정규장 종료",
            "STALE_ORDERBOOK": "최신 호가 대기 · 모의 체결 보류",
            "INVALID_OR_STALE_ORDERBOOK": "호가 형식·수신 시각 확인 필요",
            "ENTRY_HISTORY_INCOMPLETE": "당일 분봉 누락 · 신규 매수 보류",
            "ENTRY_HISTORY_UNAVAILABLE": "매수 판단용 분봉 확인 필요",
            "ENTRY_HISTORY_WARMUP": "개장 후 분봉 수집 중",
            "ENTRY_HISTORY_STALE": "최신 완료 분봉 대기",
            "ENTRY_HISTORY_INVALID": "분봉 순서·형식 오류 · 신규 매수 보류",
            "HISTORY_REPAIR_WAIT_NEW_BAR": "분봉 복구 완료 · 다음 새 분봉까지 매수 대기",
            "ENGINE_PAUSED": "신규 모의매수 중지", "WORKER_FAILED": "작업 실패 · 원인 점검 필요"}.get(text, text)


def work_window_notice(window):
    if not window:
        return ""
    return f"""<section class="box"><h2>과거 일시 작업 예약 기록</h2>
<p>{esc(time_ko(window.get('started_at')))} ~ {esc(time_ko(window.get('deadline')))}의 기록이에요.
당시 상태: {esc(window.get('status') or '확인 전')} · 종료 기록: {esc(time_ko(window.get('ended_at')))}</p>
<p class="small-note">현재 공개 시세 수집 예약과 구분되는 과거 기록이에요.
이 기록이 현재 예약이나 자동 코드 개발을 뜻하지 않아요.</p></section>"""


def observation_notice(record):
    if not record:
        return ""
    labels = {"RUNNING": "수집 중으로 기록됨", "COMPLETED": "수집 종료", "STOPPED": "중지 요청으로 종료"}
    status = labels.get(record.get("status"), "수집 상태 확인 필요")
    try:
        last = datetime.fromisoformat(record["last_received_at"].replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - last).total_seconds()
        if record.get("status") == "RUNNING" and not 0 <= age <= 30:
            status = "최근 기록이 오래됨 · 수집 상태 확인 필요"
    except (KeyError, TypeError, ValueError):
        status = "최근 기록 시각 확인 필요"
    symbols = record.get("symbols") or {}
    cells = "".join(
        f"<tr><td>{symbol}</td><td>{esc(num((symbols.get(symbol) or {}).get('available_samples'), '회'))}</td>"
        f"<td>{esc(num((symbols.get(symbol) or {}).get('fresh_trade_samples'), '회'))}</td>"
        f"<td>{esc(num((symbols.get(symbol) or {}).get('fresh_book_samples'), '회'))}</td></tr>"
        for symbol in ("SOXL", "TQQQ")
    )
    return f"""<section class="box"><span class="eyebrow">주문 없이 시세 수신 상태 관찰</span><h2>{esc(status)}</h2>
<p>{esc(time_ko(record.get('first_received_at')))} ~ {esc(time_ko(record.get('last_received_at')))}에 저장한
{esc(num(record.get('sample_count'), '개 표본'))}이에요. 현재 화면은 이 시점의 기록이며 실시간 상태가 아니에요.</p>
<table><thead><tr><td>종목</td><td>시세 기록 있음</td><td>15초 이내 체결가</td><td>2초 이내 호가</td></tr></thead><tbody>{cells}</tbody></table>
<p>연결·조회 확인 {esc(num(record.get('connected_reconciled_samples'), '회'))} ·
긴 관찰 간격 {esc(num(record.get('long_poll_gaps'), '회'))} · 최대 관찰 간격 {esc(num(record.get('max_poll_gap_seconds'), '초', 1))}</p>
<p class="small-note">5초 간격의 상태 표본으로 정확한 장애 지속시간을 계산할 수는 없어요.
TQQQ의 실시간 시세가 없으면 0회로 남겨요. 과거 자료 수집과도 별개이며, 모의 주문 체결 성과나 완료된 운용 거래일로 세지 않아요.</p></section>"""


def market_journal_notice(record):
    if not record or not record.get("status"):
        return ""
    labels = {"RUNNING": "시세 도착 순서를 기록하고 있어요", "COMPLETE": "정해진 기록 시간이 끝났어요",
              "STOPPED": "시세 상세 기록을 중지했어요", "LIMITED": "저장 용량 한도에서 기록을 끝냈어요",
              "FAILED": "시세 상세 기록이 중단됐어요", "DISABLED": "시세 상세 기록을 시작하지 않았어요"}
    label = labels.get(record.get("status"), "상세 기록 상태 확인이 필요해요")
    counters = record.get("callback_capture") or {}
    return f"""<section class="box"><span class="eyebrow">나중에 체결 과정을 검증할 관찰 자료</span>
<h2>{esc(label)}</h2><p>{esc(time_ko(record.get('started_at')))}에 시작한 별도 기록이에요.
현재 화면에 반영된 마지막 도착 시각은 {esc(time_ko(record.get('last_received_at')))}이에요.</p>
<div class="grid"><div class="metric"><small>저장된 도착 기록</small><strong>{esc(num(record.get('events'), '개'))}</strong></div>
<div class="metric"><small>형식 확인 후 제외된 기록</small><strong>{esc(num(record.get('rejected'), '개'))}</strong></div>
<div class="metric"><small>저장 대기·오류로 빠진 기록</small><strong>{esc(num(counters.get('discarded'), '개'))}</strong></div></div>
<p>종료 시각: {esc(time_ko(record.get('deadline')))} · 저장량: {esc(num(record.get('bytes'), '바이트'))}
 / 한도 {esc(num(record.get('max_bytes'), '바이트'))}</p>
<p class="small-note">실제로 프로그램에 도착한 체결가·호가의 순서를 따로 보관해요. 개인 주문·인증정보는 제외해요.
시작 전 자료나 연결 공백을 채워 넣지 않으며, 실제 주문 또는 모의 체결 성과가 아니에요.
정규장 전체를 수집했다는 뜻도 아니며, 종료 후 파일 검증과 별도 모의 실행이 필요해요.</p></section>"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=PROJECT / "frontend/public/research/readiness.html")
    args = parser.parse_args(argv)
    root = PROJECT / "data/research-forward"
    audit_view = load_verified_audit(PROJECT)
    issues = []
    active = read_optional(root / "active.json", issues)
    engineering = read_optional(root / "engineering.json", issues) or {}
    work_window = read_optional(root / "development-window.json", issues)
    observation_record = read_optional((PROJECT / "data/runtime-observation/latest.json"), issues)
    diagnostics_link = ("<section class='box'><h2>수신 자료를 이용한 가상 청산 점검</h2>"
                        "<p>고정된 도착 기록에서 호가의 시간 조건과 가상 1주 보유의 청산 절차를 검사했어요. "
                        "실제 매수나 전략 수익률 검증은 아니에요.</p>"
                        "<a href='execution-diagnostics.html'>시세 도착·가상 청산 점검 보기 →</a></section>"
                        if (PROJECT / "frontend/public/research/execution-diagnostics.html").exists() else "")
    signal_archive_link = ("<section class='box'><h2>보존된 신호 분석 결과</h2>"
                           "<p>입력·선택·결과를 실행별로 보존하고 실제 기록에서 화면을 생성해요. "
                           "기존 자료의 재현 확인이며 새로운 수익성 근거는 아니에요.</p>"
                           "<a href='signal-lab-latest.html'>보존된 최신 신호 분석 보기 →</a></section>"
                           if (PROJECT / "frontend/public/research/signal-lab-latest.html").exists() else "")
    latest, protocol, cohort = {}, {}, None
    if active and isinstance(active.get("cohort"), str):
        candidate = (root / active["cohort"]).resolve()
        if candidate.is_relative_to(root) and candidate != root:
            cohort = candidate
            latest = read_optional(cohort / "latest.json", issues) or {}
            protocol = read_optional(cohort / "protocol.json", issues) or {}
        else:
            issues.append("등록된 관찰 묶음의 경로를 확인하지 못했어요.")
    gates = latest.get("gates") or protocol.get("gates") or {}
    rows = latest.get("rows") or []
    gates = gates if isinstance(gates, dict) else {}
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    stage, explanation = audit_view["stage"], audit_view["explanation"]
    sealed_at = latest.get("sealed_at") or protocol.get("sealed_at")
    first = audit_view["prospective"].get("first_eligible_session")
    runtime = engineering.get("runtime") or {}
    automation = engineering.get("automation") or {}
    live_value = runtime.get("live_armed")
    live = "꺼짐" if live_value is False else "켜짐 · 현재 설정 확인 필요" if live_value is True else "확인 전"
    online = runtime.get("engine_online")
    engine = "응답 확인됨" if online is True else "응답 확인 안 됨" if online is False else "확인 전"
    source = {"demo": "합성 시세", "toss_rest": "토스 API 시세", "toss": "토스 시세"}.get(runtime.get("source"), runtime.get("source") or "확인 전")
    worker = {"RUNNING": "실행 중", "running": "실행 중", "STOPPED": "정지", "stopped": "정지", "IDLE": "대기", "idle": "대기", "FAILED": "작업 실패 · 원인 점검 필요", "failed": "작업 실패 · 원인 점검 필요"}.get(runtime.get("worker_status"), runtime.get("worker_status") or "확인 전")
    ws = {"CONNECTED": "연결됨", "DISCONNECTED": "연결 끊김", "CONNECTING": "연결 시도 중", "FAILED": "연결 실패"}.get(runtime.get("ws_status"), runtime.get("ws_status") or "확인 전")
    paused = runtime.get("paused")
    observation = "신규 모의매수 중지 · 시세 점검" if paused is True else "신규 모의매수 중지 설정 없음" if paused is False else "확인 전"
    auto_status = {"ACTIVE": "과거 Codex 예약 활성 기록", "PAUSED": "과거 Codex 예약 중지 기록", "NOT_CONFIGURED": "예약 없음"}.get(automation.get("status"), "설정 확인 전")
    schedule = automation.get("schedule") or "과거 예약 기록"
    work_notice = audit_notice(audit_view) + operations_notice(PROJECT)
    cards = []
    for symbol in ("SOXL", "TQQQ"):
        row = next((r for r in rows if r.get("symbol") == symbol), {})
        count = row.get("sessions")
        result = row.get("result") or {}
        stress = row.get("stress") or {}
        assessment = row.get("assessment") or {}
        result = result if isinstance(result, dict) else {}
        stress = stress if isinstance(stress, dict) else {}
        assessment = assessment if isinstance(assessment, dict) else {}
        populated = isinstance(count, int) and count > 0
        row_passed = False
        label = "이전 기간 진단 자료" if populated else "이전 기간 기록 대기"
        trades = result.get("trade_count")
        session_gate, trade_gate = gates.get("min_sessions"), gates.get("min_trades")
        session_fraction = min(100, count / session_gate * 100) if type(count) is int and type(session_gate) is int and session_gate > 0 else 0
        trade_fraction = min(100, trades / trade_gate * 100) if type(trades) is int and type(trade_gate) is int and trade_gate > 0 else 0
        reasons = ["평가 종료일이 미리 등록되지 않은 이전 기간이므로 채택 판단에 사용하지 않아요."] + list(assessment.get("reasons") or [])
        metric_rows = [
            ("비용 차감 계좌 수익률", percent(result.get("return_pct")), tone(result.get("return_pct"))),
            ("비용 차감 순손익", dollars(result.get("net_pnl")), tone(result.get("net_pnl"))),
            ("비용 악화 후 수익률", percent(stress.get("return_pct")), tone(stress.get("return_pct"))),
            ("최대 낙폭", percent(result.get("max_drawdown_pct")), "negative" if populated else ""),
            ("누적 수수료", dollars(result.get("fees")), ""),
            ("총이익 / 총손실", num(result.get("profit_factor"), decimals=2), ""),
            ("최고 수익 하루 제외 손익", dollars(result.get("pnl_without_best_day")), tone(result.get("pnl_without_best_day"))),
            ("일평균 손익의 통계 하한", dollars(assessment.get("bootstrap_lower_daily_usd")), tone(assessment.get("bootstrap_lower_daily_usd"))),
        ]
        table = "".join(f"<tr><td>{esc(k)}</td><td class='{css}'>{esc(v)}</td></tr>" for k, v, css in metric_rows)
        expected = latest.get("expected_sessions")
        coverage = f"현재까지 완료될 수 있었던 정규장 {num(expected, '일')} 중 관측 {num(count, '일')}"
        cards.append(f"""<article class="box symbol-card"><div class="symbol-head"><div><span class="eyebrow">이전 기간 · 독립 계좌 재생</span><h2>{symbol}</h2></div><span class="badge {'review' if row_passed else 'wait'}">{label}</span></div>
<p>시간대별 노이즈 돌파 · 매수 전용 · 장중 손절 접촉 근사</p>
<div class="progress-label"><span>이전 기간 관측 거래일</span><b>{num(count)} / {num(session_gate)}일</b></div><div class="progress"><i style="width:{session_fraction:.2f}%"></i></div>
<div class="progress-label"><span>완료된 거래</span><b>{num(trades)} / {num(trade_gate)}회</b></div><div class="progress"><i style="width:{trade_fraction:.2f}%"></i></div><p class="tiny">{esc(coverage)}</p>
<table><tbody>{table}</tbody></table><p class="small-note">{'종료된 5분봉으로 사후 재생한 계좌 결과예요.' if populated else '새 관찰이 없으면 0%로 표시돼도 수익성을 판단할 수 없어요.'}</p>
<details><summary>진단 조건과 제한</summary>{listing(latest.get('live_blockers') if row_passed else reasons, '평가 기록 확인이 필요해요.')}</details></article>""")
    remaining = list(engineering.get("remaining") or []) + issues
    if not protocol:
        remaining.append("고정된 관찰 규칙 기록을 기다리고 있어요.")
    if not latest:
        remaining.append("앞으로 기간 검증의 첫 평가 기록을 기다리고 있어요.")
    blockers = latest.get("live_blockers") or ["새 기간 성과 기준 통과 필요", "실시간 시세·모의 주문 지연·재시작 관찰 필요"]
    checks = engineering.get("checks") or []
    provenance = protocol.get("provenance")
    source_text = "기록 없음" if provenance is None else json.dumps(provenance, ensure_ascii=False, indent=2)
    source_rows = []
    if isinstance(provenance, dict):
        for symbol, intervals in provenance.items():
            if not isinstance(intervals, dict):
                continue
            for interval, record in intervals.items():
                if isinstance(record, dict) and record.get("provider"):
                    label = {"5m": "5분봉", "1d": "일봉"}.get(interval, interval)
                    source_rows.append(f"<tr><td>{esc(symbol)} · {esc(label)}</td><td>{esc(record['provider'])}</td><td>{esc(time_ko(record.get('received_at')))}</td></tr>")
    source_table = ("<table><tbody>" + "".join(source_rows) + "</tbody></table>"
                    if source_rows else "<p class='muted'>아직 저장된 수집 출처가 없어요.</p>")
    gate_items = [
        "사전등록한 새 120거래일 전부 관찰 후 단 한 번 평가 · 전체 후보 보고와 봉인 검증",
        f"새로 완료된 정규장 {num(gates.get('min_sessions'))}일 이상·완료 거래 {num(gates.get('min_trades'))}회 이상",
        "기본 비용과 비용 악화 조건 모두 순이익 양수",
        f"총이익/총손실 {num(gates.get('min_profit_factor'), decimals=2)} 이상·최대 낙폭 {num(gates.get('max_drawdown_pct'), '%', 1)} 이내",
        "최고 수익 하루를 제외해도 이익·당일 청산 완료·관측 누락 없음",
        f"일별 평균 손익의 통계 하한 양수: {num(gates.get('bootstrap_block_days'))}일 묶음으로 {num(gates.get('bootstrap_samples'))}회 재표집",
    ]
    generated = time_ko(datetime.now(timezone.utc).isoformat())
    title_status = "봉인 확인됨" if audit_view["verified"] and audit_view["prospective"] else "검증 확인 필요"
    html_text = f"""<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>자동매매 준비 현황 | 투자 연구실</title>
<style>*{{box-sizing:border-box}}body{{margin:0;background:#f5f7fb;color:#17263c;font:15px/1.75 "Malgun Gothic",sans-serif}}main{{max-width:1200px;margin:30px auto;padding:0 25px}}a{{color:#2563eb;text-decoration:none}}a:hover{{text-decoration:underline}}h1{{font-size:32px;letter-spacing:-.8px;line-height:1.45;margin:10px 0}}h2{{font-size:20px;margin:0 0 10px}}h3{{font-size:16px;margin:0 0 6px}}p{{margin:8px 0;color:#64758c}}.eyebrow{{font-size:11px;letter-spacing:.6px;font-weight:bold;color:#3275d2}}.top{{display:flex;align-items:center;justify-content:space-between;font-size:12px;gap:15px}}header{{margin:28px 0}}.box{{background:white;border:1px solid #e0e6ef;border-radius:16px;padding:24px;margin:20px 0}}.hero{{background:#edf4ff;border-color:#cbdcf4;display:grid;grid-template-columns:1.45fr 1fr;gap:30px}}.hero strong{{font-size:27px;display:block}}.hero .side{{border-left:1px solid #cbd9ee;padding-left:25px}}.hero .side strong{{font-size:20px}}.badge{{display:inline-block;border-radius:20px;padding:4px 10px;font-size:11px;font-weight:bold;white-space:nowrap}}.wait{{background:#edf2f9;color:#687a92}}.review{{background:#e4f0ff;color:#2563eb}}.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}}.metric{{padding:19px;background:white;border:1px solid #e0e6ef;border-radius:14px}}.metric strong{{font-size:21px;display:block;line-height:1.5;margin:4px 0}}small,.tiny{{font-size:11px;color:#718198}}.columns{{display:grid;grid-template-columns:1fr 1fr;gap:20px}}.columns .box{{min-width:0;margin:20px 0 0}}.symbol-head{{display:flex;align-items:center;justify-content:space-between;gap:15px}}.symbol-head h2{{font-size:25px;margin:0}}.symbol-card>p{{font-size:12px}}.progress-label{{display:flex;justify-content:space-between;font-size:12px;margin:20px 0 5px;gap:10px}}.progress{{height:7px;background:#eaf0f7;border-radius:5px;overflow:hidden}}.progress i{{display:block;height:100%;background:#4a85db;border-radius:5px}}table{{width:100%;border-collapse:collapse;margin-top:20px}}td{{border-bottom:1px solid #edf1f6;padding:10px 0;font-size:12px}}td:last-child{{text-align:right;font-weight:bold;white-space:nowrap}}.positive{{color:#2775ce}}.negative{{color:#c04e60}}.small-note{{font-size:12px;border-left:3px solid #9db9e1;padding-left:10px;margin-top:15px}}details{{margin-top:16px}}summary{{cursor:pointer;font-size:13px;color:#43658b}}ul{{margin:12px 0 0;padding-left:20px}}li{{font-size:13px;margin:7px 0;color:#62748c}}.muted{{color:#74849a;font-size:13px}}.facts{{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:18px}}.facts span{{display:block;font-size:11px;color:#728298}}.facts b{{font-size:13px;font-weight:500;overflow-wrap:anywhere}}.notice{{background:#f7f9fc;border-radius:10px;padding:15px 18px;margin-top:16px;font-size:13px;color:#61738d}}pre{{font:12px/1.9 "Malgun Gothic",sans-serif;white-space:pre-wrap;overflow-wrap:anywhere;color:#6a7c93}}.footer{{font-size:12px;margin:28px 0 50px}}.check-count{{font-size:27px;font-weight:bold;color:#1d3659}}.steps{{counter-reset:step}}.step{{display:flex;gap:13px;margin:18px 0}}.step:before{{counter-increment:step;content:counter(step);background:#eaf1fc;color:#3374cd;width:25px;height:25px;flex:0 0 25px;border-radius:50%;text-align:center;font-weight:bold;font-size:12px}}.step p{{font-size:13px;margin:2px 0}}.status-line{{display:flex;justify-content:space-between;gap:14px;border-bottom:1px solid #edf1f6;padding:10px 0;font-size:13px}}.status-line span{{color:#718198}}.status-line b{{font-weight:500;text-align:right;overflow-wrap:anywhere}}@media(max-width:850px){{.grid{{grid-template-columns:1fr 1fr}}.hero{{grid-template-columns:1fr;gap:15px}}.hero .side{{border-left:0;border-top:1px solid #cbd9ee;padding:16px 0 0}}.columns{{grid-template-columns:1fr;gap:0}}}}@media(max-width:480px){{main{{padding:0 14px}}h1{{font-size:27px}}.box{{padding:18px}}.metric{{padding:14px}}.metric strong{{font-size:18px}}.facts{{grid-template-columns:1fr}}.top{{align-items:start}}}}</style>
<main><div class="top"><a href="/">← 투자 연구실 홈</a><span>저장된 상태 기준 · {esc(generated)}</span></div>
<header><span class="eyebrow">개발 점검과 전략 검증을 따로 확인해요</span><h1>자동매매 준비, 어디까지 왔을까?</h1><p>프로그램이 정상 동작하는지와 매매 규칙이 새 시장에서도 이익을 내는지는 다른 문제예요.<br>확인된 기록과 아직 기다려야 하는 근거를 함께 보여드려요.</p></header>
<details><summary>과거 일시 작업 기록</summary>{work_window_notice(work_window)}</details>
{work_notice}
<section class="box hero"><div><span class="eyebrow">전략 검증 상태</span><strong>{esc(stage)}</strong><p>{esc(explanation)}</p></div><div class="side"><span class="eyebrow">실제 주문은 별도 결정</span><strong>기준 통과 = 추가 검토 후보</strong><p>이 화면의 검사는 실거래를 켜지 않아요. 실시간 모의 운용과 운영 조건을 따로 확인한 뒤 실제 자금 투입 여부를 결정해야 해요.</p></div></section>
<div class="grid"><div class="metric"><small>기능 테스트 기록</small><strong>{esc(num(engineering.get('tests_passed'), '개 통과'))}</strong><small>{esc(time_ko(engineering.get('verified_at')))}</small></div><div class="metric"><small>고정된 관찰 규칙</small><strong>{esc(title_status)}</strong><small>두 종목 · 각각 독립 계좌</small></div><div class="metric"><small>첫 관찰 대상 거래일</small><strong>{esc(first or '기록 대기')}</strong><small>미국 동부 정규장 날짜</small></div><div class="metric"><small>실제 주문 설정 기록</small><strong class="{'negative' if live_value is True else ''}">{esc(live)}</strong><small>기능 점검 기록 시점 기준</small></div></div>
<section class="box"><h2>이전 기간 손익 · 진단 자료</h2><p>아래 표는 기존 관찰 묶음의 원본 손익이에요. 평가 종료일을 사전등록하지 않아 채택 근거로 사용하지 않으며 새 120거래일 표본과 합치지 않아요.</p><div class="facts"><div><span>규칙을 고정한 시각</span><b>{esc(time_ko(sealed_at))}</b></div><div><span>마지막 전략 평가</span><b>{esc(time_ko(latest.get('as_of')))}</b></div><div><span>관찰 묶음</span><b>{esc(latest.get('protocol_id') or (cohort.name if cohort else '기록 대기'))}</b></div><div><span>자료와 체결의 의미</span><b>과거에 수집한 5분봉으로 매매를 재생</b></div></div><div class="notice"><b>실시간 모의 주문의 체결 기록이 아니에요.</b> 정규장이 끝나고 10분 이상 지난 뒤 완전한 자료를 저장하고, 고정한 규칙을 재생해요. 실제 호가·체결 지연·주문 대기열·연결 중단 대응은 별도 관찰이 필요해요.</div></section>
<div class="columns">{''.join(cards)}</div>
{observation_notice(observation_record)}
{market_journal_notice(runtime.get('market_journal'))}
{diagnostics_link}
{signal_archive_link}
<div class="columns"><section class="box"><span class="eyebrow">프로그램 품질</span><h2>기능 점검에서 확인한 것</h2><div class="check-count">{esc(num(engineering.get('tests_passed'), '개 통과'))}</div><p class="tiny">최근 확인: {esc(time_ko(engineering.get('verified_at')))} · 테스트 통과가 전략 수익성을 뜻하지 않아요.</p>{listing(checks, '아직 저장된 기능 점검 항목이 없어요. 확인하지 않은 항목을 통과로 표시하지 않아요.')}</section><section class="box"><span class="eyebrow">남은 작업</span><h2>계속 확인할 부분</h2>{listing(remaining, '추가 기능 작업은 상태 기록에 등록되어 있지 않아요. 전략 관찰과 아래 운영 검토는 별도로 남아 있어요.')}<div class="notice">{listing(blockers, '추가 운영 검토 기록이 필요해요.')}</div></section></div>
<section class="box"><h2>전략 후보가 통과해야 하는 기준</h2>{listing(gate_items if gates else [], '고정된 기준 파일을 기다리고 있어요. 기준이 확인되기 전에는 후보를 통과시키지 않아요.')}<p class="small-note">최종 판단은 새 120거래일이 끝난 뒤예요. 60일이나 30회를 채우는 것만으로 통과하지 않아요. 비용·손실·하루 의존도·누락 자료·통계 하한을 함께 확인해요. 이 기준들도 미래 이익을 보장하지 않아요.</p></section>
<div class="columns"><section class="box"><h2>작업 방식과 운영 기록</h2><div class="status-line"><span>과거 Codex 후속 작업 예약</span><b>{esc(auto_status)}</b></div><div class="status-line"><span>당시 저장된 일정</span><b>{esc(schedule)}</b></div><div class="status-line"><span>프로그램 응답</span><b>{esc(engine)}</b></div><div class="status-line"><span>설정된 시세 출처</span><b>{esc(source)}</b></div><div class="status-line"><span>실시간 시세 연결</span><b>{esc(ws)}</b></div><div class="status-line"><span>모의 관찰 상태</span><b>{esc(observation)}</b></div><div class="status-line"><span>작업 실행 상태</span><b>{esc(worker)}</b></div><div class="status-line"><span>최근 제한 사유</span><b>{esc(block_label(runtime.get('last_block')))}</b></div><p class="tiny">최근 운영 확인: {esc(time_ko(runtime.get('observed_at')))}. 프로그램 응답과 시세 연결은 별도 상태예요. 페이지 갱신만으로 새로운 검사나 주문을 실행하지 않아요.</p></section><section class="box steps"><h2>연구와 운영에서 확인할 순서</h2><div class="step"><div><h3>새로 완료된 거래일 확보</h3><p>빠진 봉·거래량·분할 등 자료를 확인하고 첫 저장 기록을 보존해요.</p></div></div><div class="step"><div><h3>같은 규칙으로 성과 점검</h3><p>불리한 결과도 누적해요. 기준을 바꾸고 이전 성과를 이어 붙이지 않아요.</p></div></div><div class="step"><div><h3>실시간 모의 운용 별도 확인</h3><p>프로그램이 켜진 동안 시세 수신, 주문 지연, 재시작·연결 복구를 관찰해요. 꺼진 동안의 실시간 기록을 만들어 채우지 않아요.</p></div></div></section></div>
<details><summary>자금·비용·판단 규칙과 자료 출처</summary><section class="box"><h3>독립 계좌와 비용</h3><p>각 종목은 100만 원을 참고 환율 1,352.95원/달러로 환산한 $739.12 독립 계좌예요. 실제 환전이나 두 종목 합산 운용이 아니에요. 진입 시 최대 20% 비중, 계획 위험 0.5%, 정수 수량을 적용해요.</p><p>기본 매수·매도 수수료는 각각 0.1%, 전체 스프레드 4bp, 편도 슬리피지 2bp예요. 비용 악화는 수수료 각각 0.2%, 스프레드 8bp, 편도 슬리피지 5bp로 다시 계산해요. 매도 부대 비용도 반영하며 실제 계좌 청구·세금·환전 비용은 별도 확인 대상이에요.</p><h3>체결 근사와 연구 제한</h3><p>{esc(protocol.get('stop_rule') or '규칙 기록 대기')}</p><p>{esc(protocol.get('statistical_rule') or '통계 기준 기록 대기')}</p><p>손절가를 건드린 봉, 시가 갭, 손절·목표 동시 접촉을 보수적으로 계산해도 실제 체결을 재현하는 것은 아니에요. 예정 위험이나 일일 손실 감시가 실제 손실 상한을 보장하지 않아요.</p><h3>규칙 고정 시 수집한 자료</h3>{source_table}<details><summary>원본 수집 기록 자세히 보기</summary><pre>{esc(source_text)}</pre></details><p><a href="https://concretumgroup.com/backtesting-7-years-of-free-data-beat-the-market-an-effective-intraday-momentum-strategy-for-the-sp500-etf-spy/" target="_blank" rel="noopener">노이즈 돌파 원저자 공개 자료 ↗</a> · 원문의 양방향·비중·비용 조건과 우리 적용 조건은 달라요.</p></section></details>
<p class="footer"><a href="/research/rebound-lab.html">반등 전략 · 본전 이동 연구실</a> · <a href="/research/sourced-strategies.html">국내·해외 전략 비교</a> · <a href="/research/signal-lab.html">신호 분석실</a> · <a href="/research/cash-first.html">현금 대기·추세 전략</a></p></main></html>"""
    destination = args.output.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(html_text, encoding="utf-8")
    print(f"Saved readiness snapshot: {stage}; {len(rows)} candidate records; {len(issues)} data-read issues.")


if __name__ == "__main__":
    main()
