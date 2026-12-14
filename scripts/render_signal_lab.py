"""Render a self-contained interactive signal diagnostic page and Korean report."""
import json
from pathlib import Path

from backend.app.research_runs import atomic_bytes, latest_run

LABELS = dict(raw="진입 모양만",trend15="15분 추세 추가",trend15_60="15·60분 추세 추가",full="전체 필터",
              without_trend15="15분 추세 제외",without_trend60="60분 추세 제외",without_chop="횡보 필터 제외",
              without_day_drop="급락 필터 제외",without_volatility="변동성 필터 제외",without_cost="비용 여유 제외",without_budget="수량 예산 제외")


def load_study(folder):
    record = latest_run(folder)  # A broken latest pointer must not fall back to old results.
    source = record[0] if record else folder
    report = json.loads((source / "result.json").read_bytes())
    events = {p: json.loads((source / f"events-{p}.json").read_bytes()) for p in report["matrix"]}
    provenance = ({"kind": "verified_archive", "run_id": source.name,
                   "completed_at": record[1]["completed_at"]} if record else
                  {"kind": "legacy", "run_id": None, "completed_at": None})
    coverage = source / "coverage.json"
    provenance["coverage"] = json.loads(coverage.read_bytes()) if record and coverage.exists() else None
    return report, events, provenance


def average(value):
    return "표본 없음" if value is None else f"{value:+.3f}%"


def selection_text(report):
    selected = report["selection"].get("selected")
    if selected is None:
        return "채택 조건을 통과한 후보가 없어 연구용 계좌는 현금을 유지하도록 선택했어요."
    pattern = {"breakout": "돌파", "pullback": "눌림목"}.get(selected["pattern"], selected["pattern"])
    return f"앞선 구간에서 {pattern} · {LABELS.get(selected['profile'], selected['profile'])} 후보를 선택했어요. 운영 전략에는 적용하지 않았어요."


def main():
    r, events, provenance = load_study(Path("data/signal-lab"))
    text = """# SOXL 신호별 가격 경로 분석

원 연구 기준일: 2026-09-22. 재실행은 기존 자료의 재현 확인이며 새로운 미관찰 성과가 아니다. 기존 운영 전략·계좌·주문 설정을 변경하지 않은 연구용 기능이다.

**돌파·눌림목 신호 발생 후 5·15·30분 동안의 비용 차감 손익, 최대 상승·하락, 손절선/목표선 도달 순서를 분석했다.** 아래 값은 신호마다 독립적으로 1주를 가정한 평균이며 전체 계좌 수익률이 아니다. 100만 원 계좌에서 실제로 살 수 없는 신호도 원시 신호 분석에는 포함하고, 별도의 수량 예산 필터로 구분했다.

## 최근 한 달·토스 1분 시세

| 신호 | 표본 | 5분 뒤 평균 | 15분 뒤 평균 | 30분 뒤 평균 |
|---|---:|---:|---:|---:|
"""
    for pattern,label in (("breakout","돌파"),("pullback","눌림목")):
        xs = [x for x in r["matrix"]["minute_check"] if x["pattern"]==pattern and x["profile"]=="raw"]
        text += f"| {label} | {xs[0]['n']} | "+" | ".join(average(x['mean_net_pct']) for x in xs)+" |\n"
    text += """
원시 신호와 필터를 모두 통과한 신호, 이전 계좌 시뮬레이션은 서로 다른 집합/청산 규칙이다. 이전 눌림목 후보 계좌 수익률 +0.64%는 필터와 더 긴 보유·청산을 적용한 결과다. 이 보고서의 15분 평균과 직접 같은 지표로 비교해서는 안 된다. 모든 필터를 통과한 독립 신호의 15분 평균도 화면에서 따로 확인할 수 있다.

## 신호 정의와 중복 제거

- 신호는 완료 15분봉에서만 판단. 개장 후 60~300분, 종료까지 최소 60분 남은 구간만 관찰한다.
- 돌파: 완료 15분봉 종가가 직전 4개 봉 최고가의 1.001배 초과.
- 눌림목 모양: 직전 봉 저가가 당시 EMA8 이하이고 현재 종가가 직전 봉 고가 초과. 원시 신호에는 상승 추세를 강제하지 않으며 추세 필터 효과를 별도로 비교한다.
- 같은 패턴의 신호는 30분에 하나만 남긴다. 필터 적용 전 동일한 사건 집합에서 비교한다. 5·15·30분 모두 완전한 미래 구간이 있는 사건만 포함한다. 패턴끼리 같은 사건이 겹칠 수 있으므로 두 패턴의 성과를 합산하지 않는다.
- 비교 필터: SOXL 15분 상승 추세, SOXL·QQQ·SMH 60분 동반 상승, 방향성 0.30 이상, 시가 대비 −3% 급락 회피, 손절 거리 4% 이하, 변동폭 대비 비용 여유, 100만 원 상당 계좌의 1주 수량 예산. 전체 적용과 각각 하나씩 제외한 경우를 같은 신호 표본으로 비교한다.

## 체결·가격 경로

진입은 신호 다음 봉 시가, 종료는 실제 진입 시각에서 정확히 5·15·30분 후 시작하는 봉의 시가에 비용을 적용한다. 데이터 타임스탬프는 봉 종료 시각이므로 체결 기록의 봉 표시 시각은 실제 가정 체결 시각보다 봉 길이만큼 늦다. 마지막 봉 종가를 보면서 그 종가에 매수하는 가정은 하지 않는다.

각 신호의 손절 거리 = max(15분 ATR14×2, 신호가격×1%). 목표선은 매수가에서 같은 거리 위인 +1R, 손절선은 같은 거리 아래인 −1R. 고가·저가로 두 선 중 먼저 닿은 봉을 확인하되 같은 봉에서 모두 닿으면 판별 불가다. 판별 불가를 모두 손절 우선으로 간주한 상한과 제외한 하한을 함께 표시한다. 어느 선에도 안 닿은 사례도 별도로 센다. 이는 경로 진단이며 손절가/목표가에 실제 체결되었다는 뜻이 아니다. 시간 종료 가정 손익과 손절 우선 통계는 다른 계산이다.

최대 상승/하락은 가정 진입 체결가 대비 보유 구간 고가/저가의 변화율이다. 최대 상승은 실제 확보한 수익이 아니고 매도 수수료를 차감하지 않는다. 화면의 경로 그래프는 각 봉 종가를 연결하고 ±1R 위치를 표시한다. 개별 사건의 미래 시세는 사후 설명용이며 매수 결정이나 필터에 전달하지 않는다.

## 조건 선택과 실제 계좌 재생

시세 준비 구간은 2026-07-27~07-31, 앞선 평가 구간은 08-03~08-21, 뒤의 확인 구간은 08-24~09-21이다. 두 구간 모두 이미 이전 연구에서 관찰한 데이터이므로 미관찰 검증으로 주장하지 않는다.

매매 후보는 2개 패턴 × 3개 조합(전체 필터·60분 추세만 제외·횡보 필터만 제외), 총 6개로 미리 고정했다. 종료 시간은 15분으로 고정하고 5·30분은 진단에만 사용한다. 앞선 평가에서 신호 30건 이상·발생일 8일 이상·비용 증가 후 평균 양수·최고 수익 하루 제외 시 평균 비음수·날짜 묶음 재표본 하한 양수를 요구한다. 선택 파일을 저장한 뒤 뒤 구간을 평가한다. 뒤의 결과로 후보나 종료 시간을 다시 고르지 않는다.

재표본은 하루 안의 신호를 함께 묶어 2,000번 수행하고 난수 시드를 고정한다. 6개 후보를 감안해 하위 0.05/6 분위수를 사용한다. 이 보수적 연구 규칙도 반복 연구·짧은 기간·시장 변화에 따른 오차를 없애지는 못하며, 독립적 미래 수익을 보장하지 않는다.

조건을 통과하면 선택한 패턴/필터와 최대 15분 보유를 기존 연구용 계좌 재생기에 연결한다. 채택 여부와 실제 재생 수치는 이 실행의 선택 기록 및 아래 계좌 결과에서 확인한다. 진단의 독립 1주 가정 손익을 계좌 수익으로 합산하지 않는다. 기존 실시간 운영 전략으로 자동 등록하지 않는다.

## 데이터와 비용

공개 Yahoo SOXL·QQQ·SMH 5분봉으로 앞/뒤 구간을 같은 간격으로 비교하고, 별도의 토스 1분봉으로 재확인한다. 토스 확인에는 검증 구간 전에 완료된 15·60분봉만 준비값으로 이어 사용한다. 5분봉을 가짜 1분봉으로 펼치지 않는다. 일봉 정보는 판단일 전날까지만 참조한다. 실제 자료 범위는 실행 프로토콜과 원본 기록을 기준으로 한다.

실행 당시의 기본 비용과 비용 증가 가정은 아래 보존된 프로토콜에 표시한다. 같은 앞선 신호를 그대로 재가격한다. 실제 계좌 청구 요율·최소 수수료·환전·세금·환율 손익은 별도 확인 대상이다. 거래량 한도는 다음 봉 전체 거래량으로 근사하며 실제 대기열·지연·가격 공백을 모두 재현하지 못한다.

필터로 제외한 사건의 가상 이익과 손실은 해당 표본을 설명하는 값이다. 실제 계좌에서 피했을 손실/놓쳤을 수익의 인과적 추정으로 해석하지 않는다. 표본 수가 줄면 평균이 좋아져도 개선이 확정된 것이 아니다. 40거래일만으로 장기 성과를 입증할 수 없다.

## 재현

프로젝트 루트에서 `.venv/Scripts/python.exe -m scripts.analyze_signals`, 이어 `-m scripts.render_signal_lab` 실행. 새 실행은 `data/signal-lab/runs/<실행 식별자>`에 입력·코드·protocol·selection-lock·events·account 결과를 보존한다. 검증된 latest 기록만 새 화면에 반영하며 기존 보고서는 덮어쓰지 않는다. latest 기록이 없을 때만 이전 보고서를 읽고, 변조되거나 실패한 latest를 이전 보고서로 숨기지 않는다.
"""
    text += "\n## 이 화면의 출처와 실제 실행 설정\n\n" + selection_text(r) + "\n\n"
    text += json.dumps(dict(source=provenance, protocol=r["protocol"], account=r["account"]), ensure_ascii=False, indent=2)
    atomic_bytes(Path("../signal-lab-report-latest.md"), text.encode("utf-8"))
    atomic_bytes(Path("docs/signal-lab-latest-ko.md"), text.encode("utf-8"))
    payload = json.dumps(dict(report=r,events=events,labels=LABELS,notes=text,source=provenance,
                              selection_text=selection_text(r)),ensure_ascii=False).replace("<","\\u003c")
    template = Path("scripts/signal_lab_page.html").read_text(encoding="utf-8")
    html = template.replace("__SIGNAL_LAB_DATA__",payload)
    atomic_bytes(Path("../signal-lab-latest.html"), html.encode("utf-8"))
    for location in ("frontend/public/research","frontend/dist/research"):
        dest = Path(location)
        dest.mkdir(exist_ok=True,parents=True)
        atomic_bytes(dest/"signal-lab-latest.html", html.encode("utf-8"))
    print("Saved interactive signal lab and methodology report.")


if __name__ == "__main__":
    main()
