"""Korean presentation of a verified diagnostic artifact, never a profit ranking."""

import html
import json
from pathlib import Path

from backend.app.research_runs import atomic_bytes, latest_run
from scripts.render_readiness import time_ko


def esc(value):
    return html.escape(str(value), quote=True)


def number(value, decimals=0):
    if type(value) not in (int, float):
        return "확인 전"
    return f"{value:,.{decimals}f}"


def reason_ko(value):
    text = str(value)
    for token, label in (("MAX_DAILY_LOSS", "일일 손실 감시"), ("TRAILING_STOP", "추적 손절"),
                         ("STOP_LOSS", "고정 손절"), ("TAKE_PROFIT", "목표가 도달")):
        if token in text:
            return label
    return "보호 청산"


def render(report):
    diagnostic, probes = report["diagnostics"], report["probes"]
    snapshot = report["protocol"]["snapshot"]
    tqqq = (diagnostic.get("symbols") or {}).get("TQQQ") or {}
    coverage = ("TQQQ 도착 기록도 포함되어 있지만, 가상 청산은 SOXL만 검사했어요."
                if tqqq.get("available") else "TQQQ 실시간 자료는 포함되지 않았어요.")
    symbols = []
    for symbol, row in diagnostic.get("symbols", {}).items():
        checks = row.get("quote_checks") or {}
        age = row.get("trade_age_seconds") or {}
        symbols.append(
            f"<tr><th>{esc(symbol)}</th><td>{number(row.get('trade_arrivals'))}</td>"
            f"<td>{number(row.get('book_arrivals'))}</td>"
            f"<td>{number(checks.get('eligible'))} / {number(row.get('candidate_trade_frames'))}</td>"
            f"<td>{number(row.get('exact_duplicate_trade_frames'))}</td>"
            f"<td>{number(age.get('p50'), 3)} / {number(age.get('p95'), 3)}초</td></tr>"
        )
    cases, case_notes = [], []
    for scenario in probes.get("scenarios", []):
        counts, end = scenario.get("counts", {}), scenario.get("end", {})
        name = {"fixed": "고정 손절·목표가 가정", "trailing": "추적 손절 가정"}.get(
            scenario.get("name"), "알 수 없는 가정")
        seed_status = {"HYPOTHETICAL_POSITION_SEEDED": "가상 1주 배정",
                       "NO_ELIGIBLE_SEED": "기준 충족 자료 없음",
                       "SKIPPED_UNAFFORDABLE": "가상 자금 부족으로 제외"}.get(
            scenario.get("seed_status"), "확인 전")
        cases.append(
            f"<tr><th>{name}</th><td>{seed_status}</td><td>{number(counts.get('triggers'))}</td>"
            f"<td>{number(counts.get('orders'))}</td><td>{number(counts.get('fills'))}</td>"
            f"<td>{number(end.get('held_quantity'))}주</td>"
            f"<td>{number(end.get('pending_order_quantity'))}주</td></tr>"
        )
        seed = scenario.get("seed") or {}
        fills = scenario.get("fills") or []
        fill_note = ("기록 범위에서 모의 체결이 없어 실제 도착 자료의 청산 완료는 확인하지 못했어요."
                     if not fills else " · ".join(
                         f"{reason_ko(fill.get('reason'))}, 의도 발생 후 {number(fill.get('trigger_to_fill_arrival_ms'), 1)}ms에 모의 체결"
                         for fill in fills))
        seed_note = (f"가상 기준가 ${number(seed.get('price'), 2)} · {esc(time_ko(seed.get('received_at')))}. "
                     if seed else "가상 보유가 시작되지 않았어요. ")
        case_notes.append(f"<p><b>{name}</b> — {seed_note}{fill_note}</p>")
    return f"""<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>시세 도착과 가상 청산 점검 | 투자 연구실</title>
<style>body{{margin:0;background:#f4f6fa;color:#18263d;font-family:Arial,'Malgun Gothic',sans-serif;line-height:1.65}}main{{max-width:1120px;margin:auto;padding:36px 22px}}a{{color:#2563eb}}h1{{font-size:32px;line-height:1.35;word-break:keep-all;text-wrap:balance}}h2{{font-size:22px;margin-top:0}}.eyebrow{{color:#49627d;font-weight:700;font-size:13px}}.box{{background:white;border:1px solid #e0e7f1;border-radius:18px;padding:26px;margin:20px 0}}.notice{{background:#fff7e3;border:1px solid #eed49c;border-radius:12px;padding:18px}}.muted{{color:#5e6e85;font-size:14px}}.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse;white-space:nowrap;font-size:14px}}th,td{{padding:13px 12px;border-bottom:1px solid #e9edf4;text-align:right}}th:first-child,td:first-child{{text-align:left}}thead{{color:#526981;background:#f8fafc}}.metric{{font-size:27px;font-weight:700;color:#254e87}}code{{font-size:12px;overflow-wrap:anywhere}}@media(max-width:700px){{main{{padding:22px 14px}}.box{{padding:18px}}h1{{font-size:26px}}}}</style>
<main><a href="readiness.html">← 개발·검증 현황</a><p class="eyebrow">실제 수신 자료를 보존한 별도 진단</p>
<h1>시세 도착 순서와 가상 청산을 점검했어요</h1>
<p>거래소 시각과 프로그램 도착 시각, 앞서 받은 호가를 함께 살펴봤어요.
실제 계좌나 운영 모의매매를 시작한 결과는 아니에요.</p>
<div class="notice"><strong>수익률 비교가 아닌 실행 과정 점검이에요.</strong><br>
1주를 이미 보유했다고 가정한 두 시나리오로 청산 절차만 살펴봤어요. 실제 매수 신호·전체 전략·수익성을 검증한 결과로 사용할 수 없어요.
청산이 없거나 보유가 남아 있어도 성공이나 무손실로 판정하지 않아요.</div>
<section class="box"><span class="eyebrow">이번에 사용한 고정 복사본</span><h2>실제로 기록된 구간만 확인했어요</h2>
<p>{esc(time_ko(diagnostic.get('first_received_at')))} ~ {esc(time_ko(diagnostic.get('last_received_at')))}</p>
<div class="metric">{number(diagnostic.get('events'))}개 도착 기록</div>
<p>원본 실행: <code>{esc(snapshot['source_run'])}</code><br>복사 시각: {esc(time_ko(snapshot.get('captured_at')))}</p>
<p class="muted">처음부터 최대 16MiB까지의 완전한 줄을 한 번 복사한 자료예요. 같은 복사본으로 아래 두 검사를 진행했어요.
계속 수집 중인 전체 파일의 종료 검증이 아니며, 개장 전후의 빠진 자료를 채워 넣지 않았어요. {coverage}</p></section>
<section class="box"><h2>직전 호가의 시간 조건</h2><div class="scroll"><table><thead><tr><th>종목</th><th>체결가 도착</th><th>호가 도착</th><th>시간 조건 충족 / 후보 체결</th><th>같은 프레임 반복</th><th>거래소 시각과 도착 시각 차이<br>중앙값 / 95백분위</th></tr></thead><tbody>{''.join(symbols)}</tbody></table></div>
<p class="muted">체결보다 먼저 도착한 호가가 거래소 시각과 실제 도착 시각 기준 모두 2초 이내인지를 확인했어요.
이 숫자는 체결 가능 횟수가 아니에요. 계좌 조회·시장 일정·가격 격리 등 별도 조건은 이 표가 판정하지 않아요.
거래소 시각의 초 단위 정밀도가 섞여 있어 시각 차이를 순수한 네트워크 지연으로 해석할 수 없어요.</p></section>
<section class="box"><h2>가상의 1주 보유에서 청산 과정 확인</h2><div class="scroll"><table><thead><tr><th>미리 정한 가정</th><th>가상 초기 보유</th><th>청산 의도</th><th>모의 주문</th><th>모의 체결 기록</th><th>끝에 남은 보유</th><th>남은 주문 수량</th></tr></thead><tbody>{''.join(cases)}</tbody></table></div>
<p class="muted">최초의 조건에 맞는 체결가를 가상 보유 기준으로 삼았고, 이후 실제 기록 순서대로 기존 모의 청산 로직을 적용했어요.
가상의 매수가 실제로 가능했다는 의미는 아니에요. 주문·체결 숫자는 분할 기록을 포함할 수 있으며 실제 계좌 주문은 0건이에요.
기록이 끝나면 그대로 멈추며 종가·추가 체결·청산을 만들어 넣지 않아요.</p>{''.join(case_notes)}</section>
<section class="box"><h2>이 결과로 알 수 없는 것</h2><p>원래 엔진의 완료 분봉, 포트폴리오, 처리 지연, 브로커 조회를 모두 재현한 검사가 아니에요.
가정한 초기 상태와 로컬 거래소 일정에서의 검사이며, 전체 장의 모의 운용과 새로운 기간의 비용 차감 수익 검증은 계속 필요해요.</p>
<p class="muted">보존된 진단 실행: <code>{esc(report['run_id'])}</code><br>같은 입력·규칙·결과·코드를 실행별로 보존했으며 유리한 시나리오를 선정하지 않았어요.</p></section></main></html>"""


def main():
    record = latest_run(Path("data/market-diagnostics"))
    if record is None:
        raise ValueError("NO_VERIFIED_DIAGNOSTIC_RUN")
    report = json.loads((record[0] / "result.json").read_bytes())
    path = Path("frontend/public/research/execution-diagnostics.html")
    atomic_bytes(path, render(report).encode("utf-8"))
    print("Saved verified diagnostic presentation:", path)


if __name__ == "__main__":
    main()
