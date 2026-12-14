import { Panel } from "./components";
import { money, number } from "./api";
import type { AssetStudy } from "./types";

export default function AssetComparison({ study }: { study: AssetStudy }) {
  const joint = study.selection.joint;
  const selected = study.rows.find(r => r.symbol === joint.symbol && r.id === joint.id);
  const rows = [...study.rows].sort((a, b) => a.symbol.localeCompare(b.symbol) || b.train.net_pnl - a.train.net_pnl || a.id.localeCompare(b.id));
  return <>
    <Panel title="SOXL · TQQQ 손실 우선 비교" subtitle={study.warning}>
      <div className="notice inline">
        <b>{joint.id === "cash" ? "연구 기준 통과 후보 없음 · 선택 결과는 현금 대기" : `연구 기준 선택: ${joint.symbol} · ${selected?.label || joint.id}`}</b>
        <span>이 결과는 모의매매·실거래 전략을 자동 변경하지 않습니다.</span>
      </div>
      <p>종목별 초기 자금 <b>{money(study.capital_usd)}</b> · 두 종목에 같은 돈을 중복 투자한 수익률이 아닙니다.</p>
      <p>{study.selection_rule}</p>
      <p>{study.joint_rule}</p>
      <div className="table-wrap"><table>
        <thead><tr><th>구간</th><th>날짜 · 미국 동부</th><th>목적</th></tr></thead>
        <tbody>{(["train", "week", "day"] as const).map((p, i) => <tr key={p}>
          <td>{["앞선 기간", "지난주", "추가 확인"][i]}</td>
          <td>{study.dates[p][0]} ~ {study.dates[p].at(-1)}</td>
          <td>{i === 0 ? "이 구간으로만 후보 선택" : "선택을 바꾸지 않고 확인"}</td>
        </tr>)}</tbody>
      </table></div>
    </Panel>
    <Panel title="종목별 선택 결과" subtitle="수익이 났어도 거래 수·손실·비용 기준을 통과하지 못하면 선택하지 않습니다.">
      <div className="table-wrap"><table>
        <thead><tr><th>종목</th><th>연구 기준으로 선택</th><th>참고한 시장 지표</th></tr></thead>
        <tbody>{Object.entries(study.selection.selected).map(([symbol, id]) => <tr key={symbol}>
          <td>{symbol}</td><td>{id === "cash" ? "현금 대기" : study.rows.find(r => r.symbol === symbol && r.id === id)?.label}</td>
          <td>{study.context_symbols[symbol]?.join(" · ")}</td>
        </tr>)}</tbody>
      </table></div>
      <p>현금 기준은 달러 자금을 그대로 두어 매매 손익 0달러로 가정합니다. 이자·환전 비용·환율 변동은 포함하지 않습니다.</p>
    </Panel>
    <Panel title="전체 후보의 수익과 손실" subtitle="각 종목 안에서 앞선 기간 순손익순 · 거래 0회는 수익성이 확인된 전략이 아닙니다.">
      <div className="table-wrap"><table>
        <thead><tr><th>종목 / 방법</th><th>앞선 기간 순손익</th><th>최대 하락률</th><th>손실 난 날</th><th>지난주 순손익</th><th>추가 확인 순손익</th><th>거래 수<br/>앞선 / 주간 / 추가</th></tr></thead>
        <tbody>{rows.map(r => <tr key={r.symbol + r.id}>
          <td><b>{r.symbol}</b> · {r.label}<details><summary>선택 기준 확인</summary>
            <p>{r.train.rejection_reasons?.join(" · ") || "앞선 기간 기본 기준 통과 · 비용 스트레스 확인 필요"}</p>
            <p>최악의 하루 {money(r.train.worst_day, true)} · 최고 수익 하루 제외 {money(r.train.without_best_day, true)}</p>
            <p>진입 수량 {r.train.entry_quantities.join(" / ") || "없음"}주 · 평균 진입 금액 {money(r.train.average_entry_notional)}</p>
          </details></td>
          <td>{money(r.train.net_pnl, true)}</td><td>{number(r.train.max_drawdown_pct)}%</td><td>{r.train.loss_days}일</td>
          <td>{money(r.week.net_pnl, true)}</td><td>{money(r.day.net_pnl, true)}</td><td>{r.train.trades} / {r.week.trades} / {r.day.trades}</td>
        </tr>)}</tbody>
      </table></div>
    </Panel>
    <Panel title="비용을 불리하게 적용한 확인" subtitle="매수·매도 수수료율 두 배, 편도 슬리피지 5bp · 기본 기준 후보와 종목별 앞선 기간 손익 1위에 적용">
      <div className="table-wrap"><table>
        <thead><tr><th>구간</th><th>종목</th><th>후보</th><th>순손익</th><th>최대 하락률</th></tr></thead>
        <tbody>{[
          ...study.training_stress.map(r => ({...r, period: "앞선 기간"})),
          ...study.validation_stress.week.map(r => ({...r, period: "지난주"})),
          ...study.validation_stress.day.map(r => ({...r, period: "추가 확인"})),
        ].map(r => <tr key={r.period + r.symbol + r.id}><td>{r.period}</td><td>{r.symbol}</td><td>{r.label}</td><td>{money(r.net_pnl, true)}</td><td>{number(r.max_drawdown_pct)}%</td></tr>)}</tbody>
      </table></div>
    </Panel>
  </>;
}
