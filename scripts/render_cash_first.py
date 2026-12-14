"""Create a Korean report from saved, reproducible offline study results."""
import csv
import json
from html import escape
from pathlib import Path


def main():
    folder = Path("data/cash-first")
    r = json.loads((folder/"result.json").read_text(encoding="utf-8"))
    previous = json.loads(Path("data/github-comparison/existing.json").read_text(encoding="utf-8"))
    p = r["protocol"]
    fx = 1000000 / p["initial_capital_usd"]
    result_rows = [("기존 복합 조건", previous["return_pct"], previous["max_drawdown_pct"], previous["buy_count"], previous["fees"], None)]
    result_rows += [(x["label"], x["minute_check"]["return_pct"], x["minute_check"]["max_drawdown_pct"],
                     x["minute_check"]["trade_count"], x["minute_check"]["fees"], x["minute_check"]["cash_time_pct"]) for x in r["rows"]]
    result_rows.append(("사전 기준에 따른 최종 선택: 현금", 0,0,0,0,100))
    hold = r["benchmarks"]["minute_check"]["hold"]
    result_rows.append(("참고: 첫날 1주 매수 후 보유",hold["return_pct"],hold["max_drawdown_pct"],1,hold["fees"],0))
    md_table = "| 방식 | 수익률 | 최대 낙폭 | 진입 횟수 | 수수료 | 미보유 시간 |\n|---|---:|---:|---:|---:|---:|\n"
    for label, ret, dd, count, fee, idle in result_rows:
        md_table += f"| {label} | {ret:+.2f}% | {dd:.2f}% | {count} | ${fee:.2f} | {f'{idle:.1f}%' if idle is not None else '—'} |\n"
    cross = "| 후보 | 앞선 15일 | 뒤 20일·5분봉 | 비용 증가·5분봉 | 같은 20일·토스 1분봉 | 비용 증가·1분봉 |\n|---|---:|---:|---:|---:|---:|\n"
    for x in r["rows"]:
        cross += f"| {x['label']} | " + " | ".join(f"{x[key]['return_pct']:+.2f}%" for key in ("train","validation","validation_stress","minute_check","minute_check_stress")) + " |\n"
    best = next(x for x in r["rows"] if x["id"] == "pullback")
    without = best["minute_check"]["pnl_without_best_day"]
    md = f"""# 현금 대기를 포함한 SOXL 추세 전략 검증

분석일: 2026-09-22. 연구용 구현이며 기존 운영 엔진의 전략·실제 주문 설정은 변경하지 않았다.

**사전에 정한 채택 기준의 최종 선택은 현금이다.** 새 후보 중 눌림목형은 뒤의 한 달에서 +0.64%, 최대 낙폭 −0.45%를 기록했다. 그러나 앞선 평가 구간에서 거래가 없어 채택 근거가 없었고, 뒤의 성과도 3회 거래뿐이다. 뒤의 결과를 보고 선택을 바꾸지 않았다.

## 기존 방식과 같은 한 달·같은 1분 시세로 재확인

2026-08-24~09-21, 20거래일. 시작 자금 $739.12(100만 원 상당), 매수 시 최대 계좌 비중 20%, 정수 주식, 동일 비용 가정.

{md_table}
현금 대기는 매매 손익 0%이며 예금 이자나 환율 손익은 포함하지 않았다. 미보유 시간은 정규장 관측 시간 중 주식 보유량이 0인 비율이며 현금 자산 비중과 다르다. 보유 비교는 마지막 날 미청산 평가손익이고 진입 1회뿐이다. 기존 방식 수익률은 앞선 연구의 수정하지 않은 multifactor 실행 결과를 재사용했다. 새 후보는 완료된 15분·60분봉으로 진입을 판단하고 1분마다 보호 청산을 점검했다.

## 수익이 나도 채택하지 않은 이유

세 후보 모두 2026-08-03~08-21의 15거래일에서 0회 거래였다. 돌파형은 추세·변동성 등 조건을 통과한 7개 판단 시점에서도 1주를 사면 거래당 위험 예산을 넘어서 주문을 만들지 않았다. 거래를 만들려고 위험 한도를 늘리거나 1주를 강제로 매수하지 않았다.

이 앞선 구간만으로 선택을 고정한 결과는 현금이었다. 뒤 20거래일에서 새 후보들의 성과를 별도로 계산했으나, 이를 보고 소급하여 선택하지 않았다. 눌림목형의 뒤 구간 순이익은 ${best['minute_check']['net_pnl']:.2f}(약 {best['minute_check']['net_pnl']*fx:,.0f}원)이고 최고 수익 하루를 제외하면 ${without:.2f}로 손실이다. 이는 안정적인 수익으로 확정하기에 부족하다. 현금이 언제나 유리하다는 뜻도 아니며, 보유 비교군의 상승 수익을 놓친 기회비용이 있다.

## 구현한 세 후보

1. **돌파형:** SOXL·QQQ·SMH의 완료 60분봉에서 종가 > EMA8 > EMA21, EMA21 상승을 확인. SOXL 완료 15분봉에서도 같은 추세를 확인한 뒤 직전 4개 봉의 최고가보다 0.1% 위에서 진입.
2. **눌림목형:** 동일한 추세 조건 아래 직전 15분봉 저가가 당시 EMA8에 닿거나 내려갔고, 현재 완료 15분봉 종가가 직전 봉 고가를 회복했을 때 진입.
3. **일봉 확인 돌파형:** 돌파형에 SOXL·QQQ·SMH의 전날까지 일봉 종가 > EMA20 > EMA50 조건을 추가. 당일 최종 일봉을 미리 사용하지 않음.

공통적으로 최근 14개 15분봉의 순이동/총이동 비율이 0.30보다 낮으면 방향성이 부족하다고 보고 대기한다. 이는 경험적 필터이며 손실 확률이 계산되었다는 의미는 아니다. 당일 시가 대비 3% 이상 하락 시 신규 진입 차단. 개장 후 60~300분 사이에만 진입하며, 장이 짧은 날은 종료 60분 전부터 진입 금지.

## 위험과 청산

- 손절 거리 = 15분봉 Wilder ATR14의 2배와 가격의 1% 중 큰 값. 가격의 4%를 초과하면 신규 진입을 건너뛴다.
- 정수 수량은 매수 한도 20%, 계좌의 0.5% 예정 가격 손실, 수수료 포함 현금 한도 중 가장 작은 값으로 제한. 예정 위험에는 갭·비용 초과분이 포함되지 않아 실제 손실은 더 클 수 있음.
- 고정 1.6% 익절 없음. 진입 후 최고 종가가 최초 손절 거리만큼 상승하면, 최고 종가에서 현재 ATR의 2.5배 아래를 추적 손절선으로 사용하되 최초 손절선보다 낮추지 않음.
- 완료 15분봉 종가가 EMA21 아래로 2회 연속 내려가면 청산. 하루 신규 진입 최대 2회, 청산 후 60분 재진입 대기.
- 당일 시작 평가액 대비 0.5% 손실 또는 구간 최고 평가액 대비 2% 하락을 관측하면 보호 청산 및 신규 매수 차단. 당일 가드는 다음 거래일에 초기화되고 2% 구간 가드는 해당 재생 구간 끝까지 유지. 가격 급변으로 실제 낙폭이 설정값을 넘을 수 있음.
- 종료 직전 봉에서 청산 신호를 내어 마지막 봉 시가에 체결. 통상 야간 보유하지 않음. 모든 신호는 봉 마감 뒤 다음 봉 시가에 비용을 적용해 체결하며, 봉 내부에서 손절가에 정확히 체결되었다고 가정하지 않음.

## 구간 분리와 비용 스트레스

{cross}
지표 준비: 2026-07-27~07-31 5거래일. 앞선 평가: 08-03~08-21 15거래일. 뒤의 확인: 08-24~09-21 20거래일. 총 40거래일 확보. 후보와 위험·선택 기준은 수익률 계산 전에 저장했으며, 앞선 평가만으로 선택 파일을 저장한 후 뒤 구간을 실행했다. 뒤 구간은 앞선 구간의 지표 이력만 이어 받고 계좌는 같은 초기 자금에서 새로 시작했다. 구간 수익률을 합쳐 연속 운용 실적으로 제시하지 않았다.

채택 조건: 앞선 구간에서 완료 거래 5회 이상, 순손익 양수, 총 수익거래 이익/총 손실거래 손실 1.2 이상, 최대 낙폭 2% 이내, 최고 수익 하루 제외 시 비손실, 비용 증가 실험에서도 순손익 양수. 전부 통과한 후보 중 순손익이 높은 하나를 고르고, 없으면 현금. 이 기준은 연구용 사전 기준이지 통계적 수익 보장이 아니다.

기본 비용은 매수·매도 각 0.1%, SEC 매도 0.00206%, 기타 매도 주당 $0.000195(주문당 상한 $9.79), 스프레드 전체 4bp, 편도 슬리피지 2bp. 스트레스는 양방향 수수료 각각 0.2%, 스프레드 전체 8bp, 편도 슬리피지 5bp. 실제 계좌 청구서로 확인한 요율이 아니라 비교 가정이다. 환율은 {fx:,.2f}원/달러 고정, 환전 비용·세금·환율 변화·현금 이자는 제외.

## 데이터와 한계

공개 Yahoo Finance의 SOXL·QQQ·SMH 5분봉: 종목당 40일×78봉. 정규장 종료 시점의 추가 마커를 제외하고 거래일·봉 개수·시각 일치·OHLC 유효성을 검증했다. 일봉 필터 준비에는 2025년 이후 시세를 사용하고 반드시 판단일 이전 자료만 참조했다. 60분봉은 개장 시각 기준으로 묶으며 장 종료 전 남는 30분은 완성된 60분봉으로 취급하지 않았다.

토스 1분봉 재확인은 기존 수집 자료에서 같은 뒤 20거래일을 사용했다. 그 이전의 공개 5분봉을 완료 15분·60분봉으로만 합쳐 준비값으로 전달했으며, 5분봉을 가짜 1분봉으로 나누지 않았다. 따라서 5분과 1분 결과 차이는 출처 및 체결·보호 청산 관측 간격 차이를 함께 포함한다. 두 결과 중 높은 값만으로 채택하지 않았다.

최근 한 달은 이미 이전 연구에서 관찰한 자료이므로 완전한 미관찰 검증이 아니다. 40거래일은 여러 해의 상승장·하락장·횡보장을 대표하지 못한다. 뉴스, 주문 대기열, 지연, 호가별 체결, 실제 최소 수수료는 미모형화했으며 다음 봉 전체 거래량의 1% 한도로 체결량을 근사한다. 수익이 난 후보도 실거래로 승격하지 않았다.

재현: `.venv/Scripts/python.exe -m scripts.compare_cash_first` 이후 `-m scripts.render_cash_first`. `data/cash-first/protocol.json`에 후보·비용·원자료 해시, `selection-lock.json`에 뒤 구간 실행 전 선택 결과, 각 JSON에 전체 판단·체결·평가액 기록이 있다. 수익을 보장하는 검증은 아니며 기능 테스트와 전략 성과 검증은 구분된다.

자료: [SOXL 시세](https://finance.yahoo.com/quote/SOXL/history/), [QQQ 시세](https://finance.yahoo.com/quote/QQQ/history/), [SMH 시세](https://finance.yahoo.com/quote/SMH/history/).
"""
    Path("../cash-first-report.md").write_text(md, encoding="utf-8")
    Path("docs/cash-first-ko.md").write_text(md, encoding="utf-8")
    with Path("../cash-first-trades.csv").open("w", newline="", encoding="utf-8-sig") as f:
        keys = ["strategy","entry_time","exit_time","quantity","net_pnl","reason"]
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        for x in r["rows"]:
            detail = json.loads((folder/f"minute-check-{x['id']}.json").read_text(encoding="utf-8"))
            w.writerows(dict(t,strategy=x["label"]) for t in detail["trades"])
    table = "".join(f"<tr><td>{escape(label)}</td><td><b>{ret:+.2f}%</b></td><td>{dd:.2f}%</td><td>{count}회</td><td>${fee:.2f}</td><td>{f'{idle:.1f}%' if idle is not None else '—'}</td></tr>" for label,ret,dd,count,fee,idle in result_rows)
    evidence = "".join(f"<tr><td>{escape(x['label'])}</td>"+"".join(f"<td>{x[key]['return_pct']:+.2f}%</td>" for key in ("train","validation","validation_stress","minute_check","minute_check_stress"))+"</tr>" for x in r["rows"])
    curves = [("기존 방식", "#dc6472", previous["curve"])]
    for label, color, name in (("눌림목 후보", "#2563eb", "minute-check-pullback"),
                               ("돌파 후보", "#0c9488", "minute-check-breakout"),
                               ("선택: 현금", "#64748b", "minute_check-cash")):
        curves.append((label,color,json.loads((folder/f"{name}.json").read_text(encoding="utf-8"))["curve"]))
    paths = []
    for label,color,xs in curves:
        points = xs[::10]+xs[-1:]
        coords = " ".join(f"{65+900*i/(len(points)-1):.1f},{110-(p['equity']/739.12-1)*100*40:.1f}" for i,p in enumerate(points))
        paths.append(f'<polyline points="{coords}" fill="none" stroke="{color}" stroke-width="2.6"/>')
    grid = "".join(f'<line x1="65" x2="965" y1="{110-v*40}" y2="{110-v*40}" stroke="#e2e8f0"/><text x="12" y="{115-v*40}" fill="#64748b" font-size="14">{v:+}%</text>' for v in (-5,-3,0,1))
    legend = "".join(f'<span style="color:{color}">● {label}</span>' for label,color,_ in curves)
    html = f'''<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>현금 대기 전략 검증</title><style>
    *{{box-sizing:border-box}}body{{margin:0;background:#f4f6fa;color:#17243b;font:16px/1.75 "Malgun Gothic",sans-serif}}main{{max-width:1160px;margin:32px auto;padding:0 24px}}a{{color:#2563eb}}h1{{font-size:32px;line-height:1.35}}h2{{font-size:21px;margin-top:0}}p{{color:#59677c}}.tag{{color:#2563eb;font-size:13px;font-weight:700}}section,.card{{background:white;border:1px solid #e2e8f0;border-radius:18px;padding:24px;margin:20px 0}}.cards{{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}}.cards .card{{margin:0}}.card strong{{font-size:32px;display:block}}small{{color:#64748b}}.good{{color:#2563eb}}.notice{{background:#edf4ff;border-color:#c9ddff}}.legend{{display:flex;gap:20px;flex-wrap:wrap;font-size:14px}}.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse;white-space:nowrap}}th,td{{padding:15px 10px;border-bottom:1px solid #edf0f5;text-align:right}}th{{font-size:13px;color:#64748b}}th:first-child,td:first-child{{text-align:left}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.9 "Malgun Gothic",sans-serif}}details{{margin:24px 0}}.steps{{display:grid;grid-template-columns:repeat(3,1fr);gap:20px}}@media(max-width:700px){{main{{padding:0 16px}}h1{{font-size:25px}}.cards,.steps{{grid-template-columns:1fr}}section,.card{{padding:18px}}.card strong{{font-size:29px}}}}
    </style><main><a href="/">← 투자 연구실 홈</a><p class="tag">SOXL · 2026.09.22 연구 · 실거래 미적용</p><h1>매수하지 않는 선택까지 검증했어요</h1><p>40거래일 자료 · 3개 고정 후보 · 비용 증가 실험 · 현금 대기를 기본 선택지로 포함</p>
    <section class="notice"><h2>이번 연구의 최종 선택: 현금 대기</h2><p>앞선 평가 구간에서 채택 기준을 통과한 후보가 없었어요. 뒤의 한 달에서 수익이 나온 후보가 있어도, 결과를 보고 선택을 바꾸지 않았어요. 아래 후보 성과는 연구 결과이며 운영 전략으로 적용되지 않았어요.</p></section>
    <div class="cards"><div class="card">눌림목 후보 · 뒤의 한 달<strong class="good">+0.64%</strong><small>진입 3회 · 수수료 포함 약 6,379원 이익</small></div><div class="card">눌림목 후보 · 최대 낙폭<strong>−0.45%</strong><small>기존 방식의 같은 기간 낙폭 −5.10%</small></div><div class="card">눌림목 후보 · 미보유 시간<strong>94.3%</strong><small>조건이 맞지 않으면 대기 · 정규장 시간 기준</small></div></div>
    <section><h2>새 규칙이 매수를 거르는 순서</h2><div class="steps"><div><b>① 시장 방향 확인</b><p>SOXL·QQQ·SMH의 60분 추세가 함께 상승하는지 확인해요. 횡보하거나 당일 급락하면 대기해요.</p></div><div><b>② 진입 시점 확인</b><p>15분봉 돌파 또는 눌림목 회복이 확인될 때만 진입해요. 하루 최대 2번, 청산 뒤 60분을 기다려요.</p></div><div><b>③ 위험 예산 확인</b><p>변동성에 맞춰 손절 거리를 정하고 수량을 줄여요. 1주만 사도 위험 한도를 넘으면 사지 않아요.</p></div></div></section>
    <section><h2>최근 한 달 · 같은 토스 1분 시세로 비교</h2><p>8월 24일~9월 21일 · 시작 자금 100만 원 상당 · 매수 한도 20% · 비용 포함 계좌 수익률</p><div class="scroll"><table><thead><tr><th>방식</th><th>수익률</th><th>최대 낙폭</th><th>진입</th><th>수수료</th><th>미보유 시간</th></tr></thead><tbody>{table}</tbody></table></div><small>단순 보유는 마지막 시점의 미실현 평가손익이에요. 미보유 시간과 계좌의 현금 비중은 달라요.</small></section>
    <section><h2>누적 계좌 수익률</h2><div class="legend">{legend}</div><svg viewBox="0 0 1000 360" role="img" aria-label="기존 방식 마이너스 3.49%, 눌림목 후보 플러스 0.64%, 돌파 후보 플러스 0.28%, 최종 선택 현금 0%"><title>최근 한 달 계좌 수익률</title>{grid}{''.join(paths)}<text x="65" y="350" fill="#64748b" font-size="14">8월 24일</text><text x="900" y="350" fill="#64748b" font-size="14">9월 21일</text></svg><small>휴장·야간 생략, 표시용 10분 간격 추출. 낙폭은 전체 1분 시점으로 계산했어요.</small></section>
    <section><h2>왜 아직 수익 전략으로 채택하지 않았을까요?</h2><p><b>앞선 15거래일에는 세 후보 모두 거래가 없었어요.</b> 뒤 구간에서 눌림목형은 3회 거래로 수익을 냈지만, 가장 많이 번 하루를 제외하면 약 {abs(without)*fx:,.0f}원 손실이에요. 거래 표본과 수익의 분산이 부족해요.</p><p>최근 한 달은 이미 이전 연구에서 살펴본 자료예요. 40거래일만으로 여러 해의 상승·하락장에서 잘 작동한다고 판단할 수 없어요. 현금 대기는 손실을 피하는 동시에 상승 수익을 놓칠 수도 있어요.</p></section>
    <section><h2>다른 시세 간격과 높은 비용에서도 확인</h2><div class="scroll"><table><thead><tr><th>후보</th><th>앞선 15일</th><th>뒤 20일·5분</th><th>비용 증가·5분</th><th>뒤 20일·1분</th><th>비용 증가·1분</th></tr></thead><tbody>{evidence}</tbody></table></div><p>비용 증가 실험은 수수료 2배, 스프레드 2배, 편도 슬리피지 2bp→5bp를 적용했어요. 실제 계좌 요율·환율 변동·세금은 확인된 값으로 반영한 것이 아니에요.</p></section>
    <details><summary>전체 매매 규칙 · 채택 기준 · 데이터와 한계</summary><section><pre>{escape(md)}</pre></section></details><p><a href="/research/soxl-month-comparison.html">이전 깃허브 방식 비교 보기</a></p></main></html>'''
    Path("../cash-first.html").write_text(html, encoding="utf-8")
    for location in ("frontend/public/research", "frontend/dist/research"):
        dest = Path(location)
        dest.mkdir(parents=True, exist_ok=True)
        (dest/"cash-first.html").write_text(html, encoding="utf-8")
    print("Saved cash-first report, trade CSV, and result page.")


if __name__ == "__main__":
    main()
