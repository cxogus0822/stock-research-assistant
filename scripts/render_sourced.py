"""Render the attributed-strategy study without reselecting on validation data."""

import json
from pathlib import Path

from backend.app.research_runs import latest_report

WINDOWS = {
    "recent_1m": "최근 20일 · 토스 1분",
    "recent_5m": "최근 20일 · 공개 5분",
    "train": "앞선 선택 구간 · 공개 60분",
    "validation": "뒤 확인 구간 · 공개 60분",
}


def pct(value):
    return f"{value:+.2f}%"


def money(value):
    return f"${value:+.2f}"


def main():
    r = latest_report(Path("data/sourced-study"))
    p = r["protocol"]
    chosen = r["selection"]["selected"]
    name = (
        "현금 대기"
        if chosen == "cash"
        else next(
            x["symbol"] + " · " + x["label"] for x in r["rows"] if x["symbol"] + ":" + x["id"] == chosen
        )
    )
    report = f"""# 국내·해외 공개 매매 규칙의 SOXL·TQQQ 적용 결과

연구 계산 시각: {p.get("created_at", "기존 보고서에 기록된 시각")}. 자동매매 운영 전략에 자동 적용하지 않은 연구용 구현이다. 실제 주문·환전은 실행하지 않았다.

**앞선 선택 구간에서 고정 기준으로 결정한 결과: {name}. 뒤 확인 구간의 수익률은 {pct(r["selected_validation"]["return_pct"])}다.** 뒤 구간의 최고 성과를 보고 후보를 다시 선택하지 않았다.

## 무엇을 가져왔나

공개된 규칙이 구체적인 해외 2종·국내 2종을 별도로 구현했다. 출처에서 수익을 보고했다는 사실과 감사된 실계좌 성공은 구분했다. 이번에 확인한 논문·블로그 성과는 주로 저자 백테스트이며, 조코딩 자료는 주문 흐름을 설명하는 교육용 코드다. SOXL·TQQQ에서의 지속 수익을 보장하는 증거는 아니다.

| 후보 | 가져온 매수·매도 기준 | 근거와 우리 변경 |
|---|---|---|
| 시간대별 노이즈 돌파 | 이전 14개 완전한 거래일의 같은 시각 움직임으로 상단 밴드를 계산. 가격이 밴드와 VWAP 위에 있을 때만 매수, 다시 기준 아래면 청산 | 원문은 SPY 양방향·변동성 비중 조절. 우리는 매수 전용·공통 위험 한도·별도 최초 손절 적용. 1·5분 실험은 30분 간격, 장기 시간봉은 60분 간격 판단 |
| 첫 5분 방향 | 개장 첫 5분이 양봉이면 다음 봉 매수. 첫 5분 저가를 기준으로 손절, 최초 위험의 10배 목표 또는 마감 청산 | 원문은 매수·공매도, 저가·고가 접촉 청산. 우리는 음봉이면 현금, 완성 봉 종가에서 판단 후 다음 봉 시가 체결. 60분 자료로 첫 5분을 만들지 않음 |
| 전일 변동폭 돌파 | 오늘 시가 + 전일 고저폭 × 0.5 초과 시 매수, 하루 한 번 진입, 장 후반 청산 | 조코딩 미국주식 예제의 수학 규칙을 가져옴. 교육용 현재가·지정가 주문과 우리의 분봉 체결은 다름 |
| 노이즈 낮을 때만 돌파 | 위 돌파에 전일까지 30일 평균 노이즈 < 0.55 조건 추가 | systrader79 원형은 코인·종목 선별·익일 청산. 우리는 단일 ETF의 당일 청산 응용이며 원형 수익의 재현이 아님 |

일봉 노이즈 = 1 − |종가 − 시가| / (고가 − 저가). 평소 방향성이 약한 날이 많으면 신규 매수를 보류하는 조건이다. 노이즈 돌파는 하루 2회·청산 뒤 30분 대기, 나머지는 하루 1회 진입한다.

## 비교 자금과 체결

100만 원을 고정 참고 환율 1,352.95원/달러로 환산한 **$739.12**를 각 종목에 독립적으로 적용했다. SOXL·TQQQ 동시 운용 합산 계좌가 아니다. 각 구간은 같은 초기금액으로 새로 시작한다.

- 매수 전용, 정수 수량, 진입 시 계좌의 최대 20% 투자, 최초 손절까지 계획 위험 0.5%. 실제 다음 봉 체결 가격으로 수량을 다시 제한한다. 1주도 한도를 넘으면 매수하지 않는다.
- 고정 최초 손절은 출처의 지지선과 신호가격 −0.3% 중 낮은 값. 예정 손실 0.5%나 일일 손실 감시 2%는 실제 손실의 상한을 보장하지 않는다.
- 완성 봉 종가로 판단한 다음 봉 시가에 체결한다. 봉 안에서 손절가를 잠깐 건드리는 상황과 체결 대기열은 재현하지 않는다. 원문 접촉 손절보다 늦어질 수 있다.
- 장 마감 청산은 마지막 봉의 시가. 1분 자료 15:59, 5분 자료 15:55, 60분 자료 15:30으로 다르다. 국내 규칙은 15:45 이후 첫 가능한 봉 또는 더 이른 마감 보호 조건에서 청산한다. 조기 폐장도 반영했다.
- 수수료: 매수·매도 각 0.1%, SEC 매도금액 0.00206%, 기타 매도 주당 $0.000195. 스프레드 전체 4bp, 편도 슬리피지 2bp. 표의 수수료는 현금 비용이며 스프레드·슬리피지는 이미 체결가에 포함돼 있다.
- 비용 악화: 양방향 수수료 각각 0.2%, 스프레드 8bp, 편도 슬리피지 5bp. 실제 계좌 청구 요율·세금·환전 비용·환율 손익은 미반영 가정이다.
- 봉 거래량 1% 참여 한도. 부분 청산이 남으면 다음 봉에도 재시도하고, 당일 청산 미완료가 있으면 채택하지 않는다.

## 장기 선택과 뒤 기간 확인

선택 구간: {p["train"][0]} ~ {p["train"][1]}. 뒤 확인: {p["validation"][0]} ~ {p["validation"][1]}. 시간봉에 적용 가능한 3종 × 2종목, 총 6개 후보로 고정했다. 첫 5분 방향 후보는 이 선택에 참여하지 않는다.

앞 구간에서 완료 거래 20회 이상, 비용 차감 이익, 총이익/총손실 1.2 이상, 최대 낙폭 5% 이내, 비용 악화 후 이익, 최고 수익 하루 제외 후 비음수, 당일 청산 완료를 모두 요구했다. 통과 후보 중 앞 구간 순손익 최대 하나를 고르고 없으면 현금으로 결정한다. 이 선택을 저장한 뒤 뒤 구간을 평가했다. 이 기준 자체가 미래 수익을 입증하지는 않는다.

| 종목·후보 | 앞 수익률 | 앞 거래 수 | 앞 비용 악화 | 뒤 수익률 | 뒤 최대 낙폭 | 앞 구간 탈락 이유 |
|---|---:|---:|---:|---:|---:|---|
"""
    for x in r["rows"]:
        if "train" not in x:
            continue
        report += f"| {x['symbol']} · {x['label']} | {pct(x['train']['return_pct'])} | {x['train']['trade_count']} | {pct(x['train_stress']['return_pct'])} | {pct(x['validation']['return_pct'])} | {pct(x['validation']['max_drawdown_pct'])} | {' / '.join(x['rejected']) or '통과'} |\n"
    report += "\n장기 자료는 60분 단위 관측이며 마지막 봉만 30분이다. Noise 원문의 30분 규칙을 정확히 재현한 결과가 아니고, 개장 첫 5분 전략도 비교하지 않았다. 최근 1·5분 결과와 체결·청산 시점이 달라 직접 우열을 확정하면 안 된다.\n"
    for window in ("recent_1m", "recent_5m"):
        report += f"\n## {WINDOWS[window]}\n\n2026-08-24 ~ 2026-09-21, 같은 20거래일. 이미 이전 연구에서 관찰한 기간이므로 새로운 미관찰 검증이 아니다. 아래 결과로 장기 선택을 바꾸지 않았다.\n\n| 종목·후보 | 수익률 | 순손익 | 최대 낙폭 | 완료 거래 | 수수료 | 비용 악화 수익률 |\n|---|---:|---:|---:|---:|---:|---:|\n"
        for x in r["rows"]:
            a = x[window]
            report += f"| {x['symbol']} · {x['label']} | {pct(a['return_pct'])} | {money(a['net_pnl'])} | {pct(a['max_drawdown_pct'])} | {a['trade_count']} | ${a['fees']:.2f} | {pct(x[window + '_stress']['return_pct'])} |\n"
        if window == "recent_1m":
            b = r["existing_soxl_recent"]
            report += f"\n기존 SOXL 방식은 같은 최근 1분 구간에서 {pct(b['return_pct'])}, 최대 낙폭 {pct(b['max_drawdown_pct'])}, 매수 {b['buy_count']}회, 수수료 ${b['fees']:.2f}였다. 기존 결과 파일을 그대로 인용했으며 새로운 규칙으로 다시 계산한 값은 아니다.\n"
        for symbol in ("SOXL", "TQQQ"):
            b = r["benchmarks"][symbol][window]["hold"]
            report += f"\n{symbol} 참고: 처음 20% 한도로 매수 후 보유 {pct(b['return_pct'])}, 최대 낙폭 {pct(b['max_drawdown_pct'])}. 이는 미실현 평가손익·매수 비용·현금 배당을 포함하며 최종 매도 비용은 없다. 당일 청산 전략과 보유 기간·노출이 다르다. 현금 대기는 0%다.\n"
    missing = sorted({day for q in r["quality"].values() for day in q.get("missing_hourly_dates", [])})
    zero_volume = sorted(
        {day for q in r["quality"].values() for day in q.get("zero_volume_hourly_dates", [])}
    )
    count = r["quality"]["SOXL"]["sessions"]["60"]
    excluded = r["quality"]["SOXL"]["excluded_sessions"]["60"]
    report += f"""
## 자료의 품질과 확인 범위

공개 Yahoo 시간봉은 2024-09-24 ~ 2026-09-21에 각 종목 499거래일이 있었고, 공통 제외일 {len(excluded)}개를 빼 각 {count}개 완전한 세션을 사용했다. 시세가 비어 있는 날 {len(missing)}개와 TQQQ 거래량 0인 봉이 발견된 날 {len(zero_volume)}개를 두 종목에서 함께 제외했다. 선택 구간 {r["quality"]["SOXL"]["windows"]["train"]["sessions"]}일, 뒤 확인 구간 {r["quality"]["SOXL"]["windows"]["validation"]["sessions"]}일이다.

빈 시세 제외일: {", ".join(missing)}.

거래량 0 제외일: {", ".join(zero_volume)}.

TQQQ의 2025-11-20 2대1 주식 분할을 반영했다. 조정 시세로 지표를 만들되 과거 주문 가격·정수 수량은 당시 실제 가격 수준으로 복원했다. 보유 비교의 수량 변경과 분배금도 따로 반영했다. 현금 배당은 세전 가정이다.

제외 날짜 안의 손실이나 체결은 관찰하지 못한다. 보유 비교의 누락일 분배금은 다음 관찰일에 반영하지만, 누락일 장중 경로·최대 낙폭은 복원하지 않았다. 정제된 표본의 결과를 모든 실제 거래일의 정확한 성과로 해석하지 않는다.

최근 공개 5분봉과 저장된 토스 1분봉은 서로 다른 자료다. 일봉 고저·종가를 분봉 체결가로 섞지 않고 과거 완료 일봉만 지표에 사용한다. 오늘 미래 값은 매수 판단에 전달하지 않는다. 1분 확인의 지표 준비값에는 앞선 완전한 5분 세션의 같은 시각 정보만 이어 썼다. 누락된 1분 시세를 가짜로 만들지 않았다.

시간을 나눈 과거 실험도 실시간 선행 검증이나 실계좌 성과가 아니다. 이번에는 공개 규칙을 실험 모듈에 구현했으며, 검증 구간의 최고 수익만 보고 운영 전략을 자동 교체하지 않았다. 추가 장기 1분 자료와 실시간 모의 관찰이 있어야 원문의 세밀한 체결에 가까운 확인을 진행할 수 있다.

## 원전과 반대 증거

"""
    for meta in p["strategies"].values():
        report += f"- [{meta['origin']} · {meta['label']}]({meta['url']})\n"
    report += """- [Noise Area 원논문](https://alexandria.unisg.ch/server/api/core/bitstreams/a99aba00-f967-49b3-aceb-f544dc386e0b/content): 저자 보고 SPY 과거 모의실험. 양방향·추가 레버리지·원문 비용과 우리 실험은 다르다.
- [독립 재현자의 별도 기간 연구](https://github.com/PazSheimy/spy-intraday-momentum-oos): 원표본 재현 뒤 다른 기간에서 샤프비율 저하를 보고했다. 공개된 성공 수치를 그대로 기대 수익으로 옮기지 않은 이유다.
- [국내 운용자의 손실 일지](https://flyingkiwi.tistory.com/53): 실제 운용을 했다는 주장과 지속 수익의 입증을 구분하는 참고 사례다.

## 재현

프로젝트 루트에서 `.venv/Scripts/python.exe -m scripts.compare_sourced`, 이어 `-m scripts.render_sourced` 실행. 새 실행은 `data/sourced-study/runs/<실행번호>/`에 입력 원본·참조 소스 코드·protocol·selection-lock·체결·자산 곡선을 별도로 보존한다. 완료된 실행의 파일 해시를 검증한 뒤 `latest.json`이 가리키는 결과를 표시한다. 실행 중 소스 파일이 바뀌거나 계산이 실패하면 기존 완료 결과를 유지한다. 참조 소스 보존은 실행한 바이트코드의 독립적인 증명은 아니다. 기존 단일 폴더의 과거 결과는 그대로 보존하며 새 완료 실행이 없을 때만 표시한다.
"""
    Path("docs/sourced-strategies-results-ko.md").write_text(report, encoding="utf-8")
    Path("../sourced-strategies-report-ko.md").write_text(report, encoding="utf-8")
    payload = json.dumps(
        dict(report=r, windows=WINDOWS, selected_name=name, notes=report), ensure_ascii=False
    ).replace("<", "\\u003c")
    html = Path("scripts/sourced_page.html").read_text(encoding="utf-8").replace("__SOURCED_DATA__", payload)
    Path("../sourced-strategies.html").write_text(html, encoding="utf-8")
    Path("frontend/public/research/sourced-strategies.html").write_text(html, encoding="utf-8")
    print("Saved attributed strategy research page and Korean report.")


if __name__ == "__main__":
    main()
