import { Panel } from "./components";
import { money, number } from "./api";

export interface LaoerStudy {
  capital_usd: number;
  warning: string;
  versions: {infinite: string; vr: string};
  periods: Record<string, {warmup: string; start: string; end: string; sessions: number}>;
  rows: {id: string; period: string; symbol: string; label: string; net_pnl: number;
    return_pct: number; max_drawdown_pct: number; fees: number; fill_count: number;
    open_quantity: number; max_exposure_pct: number; stress_net_pnl: number;
    realized_pnl: number; unrealized_pnl: number; liquidation_net_pnl: number;
    blocked_days: number; last_block: string | null}[];
  notes: string[];
  sources: {title: string; url: string}[];
}

export default function LaoerComparison({study}: {study: LaoerStudy}) {
  return <>
    <Panel title="무한매수법 · VR 장기 보유 연구" subtitle={study.warning}>
      <p><b>{study.versions.infinite}</b> · {study.versions.vr}</p>
      <p>종목별 독립 자금 <b>{money(study.capital_usd)}</b> · 정수 주식 · 다음 날까지 보유 · 실거래 및 운영 전략에 연결되지 않음</p>
      <div className="notice inline"><b>수익과 손실은 보유 주식의 평가액을 포함합니다.</b><span>거래 0회는 수익성이 검증됐다는 뜻이 아닙니다. 100만 원을 20·40번 나누면 회당 예산이 1주 가격보다 작을 수 있습니다.</span></div>
    </Panel>
    {Object.entries(study.periods).map(([key,p]) => <Panel key={key} title={key === "full" ? "전체 구간" : "지난 완료 주간 · 독립적으로 시작"} subtitle={`${p.start} ~ ${p.end} · ${p.sessions}거래일 · 이전 종가 준비 ${p.warmup}`}>
      <div className="table-wrap"><table>
        <thead><tr><th>종목 / 방법</th><th>평가 포함 순손익</th><th>수익률</th><th>최대 낙폭</th><th>체결 건수</th><th>잔여 보유</th><th>수수료</th><th>비용 악화 시 손익</th></tr></thead>
        <tbody>{study.rows.filter(r => r.period === key).map(r => <tr key={r.symbol+r.id}>
          <td><b>{r.symbol}</b> · {r.label}<details><summary>손익·실행 상태</summary>
            <p>실현 손익 {money(r.realized_pnl,true)} · 평가 손익 {money(r.unrealized_pnl,true)} · 마지막 가격에 전량 청산 가정 {money(r.liquidation_net_pnl,true)}</p>
            <p>최대 주식 비중 {number(r.max_exposure_pct)}% · 예산 등 제한 {r.blocked_days}일</p>
            {r.last_block && <p>{r.last_block}</p>}
          </details></td>
          <td>{money(r.net_pnl,true)}</td><td>{number(r.return_pct)}%</td><td>{number(r.max_drawdown_pct)}%</td><td>{r.fill_count}</td><td>{r.open_quantity}주</td><td>{money(r.fees)}</td><td>{money(r.stress_net_pnl,true)}</td>
        </tr>)}</tbody>
      </table></div>
      <p>비용 악화: 양방향 수수료율 2배, 편도 슬리피지 5bp. 장 마감에 강제 청산하지 않습니다.</p>
    </Panel>)}
    <Panel title="확인한 규칙과 연구 가정" subtitle="장기 전략의 우열을 판단하려면 여러 해의 상승·하락장 검증이 필요합니다.">
      <ul>{study.notes.map(n => <li key={n}>{n}</li>)}</ul>
      <details><summary>저자 원문 출처</summary><ul>{study.sources.map(s => <li key={s.url}><a href={s.url} target="_blank" rel="noreferrer">{s.title}</a></li>)}</ul></details>
    </Panel>
  </>;
}
