import { useEffect, useState } from "react";
import { FlaskConical, Play, Upload, Download, Info } from "lucide-react";
import type { Job, Metrics, ResearchResult } from "./types";
import { get, post, money, number, strategies } from "./api";
import { Badge, Card, Panel, TradeTable, Empty } from "./components";
import { EquityChart, BarChart } from "./Charts";

import { ko, explain } from "./ko";
import { executionNames } from "./DecisionPanel";
import AssetComparison from "./AssetComparison";
import LaoerComparison from "./LaoerComparison";

export function MetricsCards({ m }: { m: Metrics }) {
  return (
    <div className="metrics research-metrics">
      <Card
        label="순손익"
        value={money(m.net_pnl, true)}
        tone={m.net_pnl >= 0 ? "positive" : "negative"}
        detail={`${number(m.total_return_pct)}% 수익률`}
      />
      <Card
        label="거래당 평균 손익"
        value={money(m.expectancy, true)}
        tone={(m.expectancy || 0) >= 0 ? "positive" : "negative"}
        detail="거래비용 차감 후"
      />
      <Card
        label="승률"
        value={`${number(m.win_rate, 1)}%`}
        detail={`${m.total_trades}회 청산 거래`}
      />
      <Card
        label="총이익 / 총손실"
        value={number(m.profit_factor)}
        detail="승률과 함께 해석"
      />
      <Card
        label="최대 자산 하락률"
        value={`${number(m.max_drawdown_pct)}%`}
        detail={`수수료 ${money(m.fees)}`}
      />
    </div>
  );
}
export function Result({ r }: { r: ResearchResult }) {
  if (r.laoer_comparison) return <LaoerComparison study={r.laoer_comparison} />;
  if (r.asset_comparison) return <AssetComparison study={r.asset_comparison} />;
  return (
    <>
      <div className="notice">
        <Info size={17} />
        <div>
          <b>{explain(r.metrics.edge_conclusion)}</b>
          <span>
            {r.source === "synthetic"
              ? "합성 데이터로 실행 경로를 검증한 결과입니다. 실제 과거 시세나 수익률이 아닙니다."
              : "업로드한 데이터의 품질과 비용 가정을 검토하세요. 결과는 미래 수익을 보장하지 않습니다."}
          </span>
        </div>
        <Badge tone="amber">{ko(r.source.toUpperCase())}</Badge>
      </div>
      <MetricsCards m={r.metrics} />
      {r.strategy_comparison?.cross_period && (
        <Panel title="지난주 1위의 별도 기간 검증" subtitle={r.strategy_comparison.cross_period.warning}>
          <p><b>{r.strategy_comparison.winner_label}</b> · 사전에 정한 연구 기준: {r.strategy_comparison.cross_period.passed_research_gate ? "통과 · 실운용 검증은 별도" : "미통과"}</p>
          <div className="table-wrap"><table>
            <thead><tr><th>기간</th><th>순손익</th><th>수익률</th><th>완료 거래</th><th>수수료 2배·불리한 체결</th></tr></thead>
            <tbody>{r.strategy_comparison.cross_period.frozen.map(x => (
              <tr key={x.period}><td>{x.period}</td><td>{money(x.net_pnl, true)}</td><td>{number(x.return_pct)}%</td><td>{x.trades}회</td><td>{money(x.stress_net_pnl, true)}</td></tr>
            ))}</tbody>
          </table></div>
          <details><summary>전체 후보의 기간별 순손익 보기 · 미국 달러</summary>
            <div className="table-wrap"><table>
              <thead><tr><th>후보</th><th>9/14~18 · 선택 구간</th><th>8/24~9/11 · 별도 구간</th><th>9/21 · 추가 확인</th></tr></thead>
              <tbody>{r.strategy_comparison.cross_period.rows.map(x => (
                <tr key={x.id}><td>{x.label}</td><td>{money(x.selection_net_pnl, true)}</td><td>{money(x.earlier_net_pnl, true)}</td><td>{money(x.later_net_pnl, true)}</td></tr>
              ))}</tbody>
            </table></div>
          </details>
        </Panel>
      )}
      {r.strategy_comparison && (
        <Panel
          title={`전략 ${r.strategy_comparison.results.length}종 비교`}
          subtitle={r.strategy_comparison.selection_basis}
        >
          <p>
            이 구간의 1위: <b>{r.strategy_comparison.winner_label}</b> · 위
            요약과 아래 거래 내역은 이 후보의 결과입니다. 운영 전략은 자동
            변경되지 않습니다.
          </p>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>후보</th>
                  <th>순손익</th>
                  <th>수익률</th>
                  <th>최대 하락률</th>
                  <th>완료 거래</th>
                  <th>전체 수수료</th>
                  <th>종료 보유</th>
                </tr>
              </thead>
              <tbody>
                {r.strategy_comparison.results.map((x) => (
                  <tr key={x.id}>
                    <td>{x.label}</td>
                    <td>{money(x.net_pnl, true)}</td>
                    <td>{number(x.return_pct)}%</td>
                    <td>{number(x.max_drawdown_pct)}%</td>
                    <td>{x.trades}회</td>
                    <td>{money(x.fees)}</td>
                    <td>{x.open_quantity}주</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {r.strategy_comparison.benchmarks && (
            <>
              <p>
                단순 비교 기준 · 같은 초기 투자 상한과 비용이지만 손절·보유
                시간이 달라 위험이 동일하지 않습니다.
              </p>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>비교 기준</th>
                      <th>순손익</th>
                      <th>계좌 수익률</th>
                    </tr>
                  </thead>
                  <tbody>
                    {r.strategy_comparison.benchmarks.map((x) => (
                      <tr key={x.id}>
                        <td>{x.label}</td>
                        <td>{money(x.net_pnl, true)}</td>
                        <td>{number(x.return_pct)}%</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
          <details>
            <summary>비교 조건과 한계</summary>
            <ul>
              {r.strategy_comparison.assumptions.map((a) => (
                <li key={a}>{a}</li>
              ))}
            </ul>
          </details>
        </Panel>
      )}
      {r.execution_comparison && (
        <Panel
          title="같은 신호 · 세 가지 체결 방식 비교"
          subtitle={r.execution_comparison.conclusion}
        >
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>체결 방식</th>
                  <th>체결률</th>
                  <th>미체결률</th>
                  <th>평균 매수가</th>
                  <th>가격 차이</th>
                  <th>순손익</th>
                  <th>전체 수수료</th>
                  <th>기회손실 추정</th>
                  <th>최대 하락률</th>
                </tr>
              </thead>
              <tbody>
                {r.execution_comparison.results.map((x) => (
                  <tr key={x.mode}>
                    <td>{executionNames[x.mode]}</td>
                    <td>{number(x.fill_rate_pct)}%</td>
                    <td>{number(x.miss_rate_pct)}%</td>
                    <td>{money(x.average_entry_price)}</td>
                    <td>{number(x.average_shortfall_bps)}bp</td>
                    <td>{money(x.net_pnl, true)}</td>
                    <td>{money(x.fees)}</td>
                    <td>{money(x.missed_opportunity_60s_usd, true)}</td>
                    <td>{number(x.max_drawdown_pct)}%</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <details className="decision-panel">
            <summary>체결 지연·보유시간·시장 상태별 성과</summary>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>방식</th>
                    <th>거래당 평균 손익</th>
                    <th>평균 체결 대기</th>
                    <th>평균 보유</th>
                    <th>스프레드 비용</th>
                    <th>남은 보유</th>
                  </tr>
                </thead>
                <tbody>
                  {r.execution_comparison.results.map((x) => (
                    <tr key={x.mode}>
                      <td>{executionNames[x.mode]}</td>
                      <td>{money(x.expectancy, true)}</td>
                      <td>
                        {number(
                          x.average_fill_delay_ms == null
                            ? null
                            : x.average_fill_delay_ms / 1000,
                        )}
                        초
                      </td>
                      <td>{number(x.average_holding_minutes)}분</td>
                      <td>{money(x.spread_cost)}</td>
                      <td>{x.open_quantity}주</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {r.execution_comparison.results.map((x) => (
              <div key={x.mode}>
                <b>{executionNames[x.mode]}</b>
                <p>
                  {x.by_regime
                    .map(
                      (g) =>
                        `${ko(g.regime)}: ${money(g.net_pnl, true)} (${g.exits}회 청산)`,
                    )
                    .join(" · ") || "청산 표본 없음"}
                </p>
              </div>
            ))}
          </details>
          <ul className="assumptions">
            {r.execution_comparison.assumptions.map((a) => (
              <li key={a}>{a}</li>
            ))}
          </ul>
          <div className="hash">
            공통 신호 {r.execution_comparison.signal_count}개 ·{" "}
            {r.execution_comparison.signal_sha256}
          </div>
        </Panel>
      )}
      <div className="research-grid">
        <Panel
          title="자산 변화"
          subtitle="미국 달러 · 남은 보유분은 마지막 종가로 평가"
        >
          <EquityChart curve={r.curve} />
        </Panel>
        <Panel title="일별 손익" subtitle="가정한 거래비용 차감 후">
          <BarChart
            data={r.metrics.daily_pnl.map((x) => ({
              label: x.date.slice(5),
              value: x.pnl,
            }))}
          />
        </Panel>
      </div>
      <div className="research-grid">
        <Panel title="통계로 보는 결과">
          <div className="facts">
            <div>
              <span>거래당 손익의 95% 신뢰구간 · 거래일 재표본 방식</span>
              <b>
                {r.metrics.expectancy_ci95_day_bootstrap
                  ?.map((x) => money(x))
                  .join(" → ") || "표본 부족 (30거래·10거래일 필요)"}
              </b>
            </div>
            <div>
              <span>샤프 / 소르티노 지수</span>
              <b>
                {number(r.metrics.sharpe)} / {number(r.metrics.sortino)}
              </b>
            </div>
            <div>
              <span>연평균 수익률 · 252거래일 이상</span>
              <b>
                {r.metrics.cagr == null
                  ? "자료 부족"
                  : number(r.metrics.cagr * 100) + "%"}
              </b>
            </div>
            <div>
              <span>SOXL / QQQ 단순 보유 · 비용 차감 전</span>
              <b>
                {number(r.benchmark_gross_return_pct.SOXL)}% /{" "}
                {number(r.benchmark_gross_return_pct.QQQ)}%
              </b>
            </div>
          </div>
        </Panel>
        <Panel title="최고 자산 대비 하락률">
          <BarChart
            data={r.metrics.drawdown
              .filter(
                (_, i) =>
                  i %
                    Math.max(1, Math.floor(r.metrics.drawdown.length / 60)) ===
                  0,
              )
              .map((x) => ({ label: x.time.slice(5, 10), value: x.value }))}
          />
        </Panel>
      </div>
      {r.sensitivity && (
        <Panel
          title="체결 비용별 결과 비교"
          subtitle="0 bp는 비교 기준이며 기본 가정이 아닙니다."
        >
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>체결 가격 차이</th>
                  <th>순손익</th>
                  <th>거래당 평균 손익</th>
                  <th>거래 내역</th>
                </tr>
              </thead>
              <tbody>
                {r.sensitivity.map((x) => (
                  <tr key={x.slippage_bps}>
                    <td>{x.slippage_bps} bp</td>
                    <td>{money(x.metrics.net_pnl, true)}</td>
                    <td>{money(x.metrics.expectancy, true)}</td>
                    <td>{x.metrics.total_trades}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      )}
      {r.walk_forward && (
        <Panel
          title="기간별 검증과 최종 미사용 데이터 평가"
          subtitle="4거래일 학습 → 2거래일 검증 · 마지막 2거래일 별도 평가"
        >
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>학습 기간</th>
                  <th>검증 기간</th>
                  <th>선택한 점수 기준</th>
                  <th>검증 구간 순손익</th>
                  <th>학습 구간의 후보별 결과</th>
                </tr>
              </thead>
              <tbody>
                {r.walk_forward.folds.map((x, i) => (
                  <tr key={i}>
                    <td>
                      {x.train_dates[0]} → {x.train_dates.at(-1)}
                    </td>
                    <td>{x.test_dates.join(" / ")}</td>
                    <td>{x.selected_threshold}</td>
                    <td>{money(x.test_metrics.net_pnl, true)}</td>
                    <td>
                      {x.candidates
                        .map((c) => `${c.threshold}: ${money(c.net_pnl)}`)
                        .join(" · ")}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="notice inline">
            <b>
              최종 미사용 구간 결과:{" "}
              {money(r.walk_forward.holdout.metrics.net_pnl, true)}
            </b>
            <span>
              고정 점수 기준 {r.walk_forward.locked_threshold} · 이 결과를 보고
              파라미터를 변경하면 새로운 미사용 평가 구간이 필요합니다.
            </span>
          </div>
        </Panel>
      )}
      <Panel title="결과에 적용한 가정">
        <ul className="assumptions">
          {r.assumptions.map((a) => (
            <li key={a}>{explain(a)}</li>
          ))}
        </ul>
        <div className="hash">데이터 식별값 · {r.dataset_sha256}</div>
      </Panel>
      <Panel title="백테스트 거래 내역">
        <TradeTable
          trades={
            r.strategy_comparison
              ? r.trades.map((t) => ({
                  ...t,
                  strategy: r.strategy_comparison!.winner_label,
                }))
              : r.trades
          }
        />
      </Panel>
    </>
  );
}
export default function Research({
  notify,
}: {
  notify: (text: string) => void;
}) {
  const [datasets, setDatasets] = useState<{ id: string; name: string }[]>([]),
    [dataset, setDataset] = useState("synthetic"),
    [strategy, setStrategy] = useState("multifactor"),
    [analysis, setAnalysis] = useState("single"),
    [slip, setSlip] = useState(2),
    [commission, setCommission] = useState(0.1),
    [capital, setCapital] = useState(10000),
    [threshold, setThreshold] = useState(7),
    [executionMode, setExecutionMode] = useState("MARKET"),
    [job, setJob] = useState<Job | null>(null),
    [history, setHistory] = useState<Job[]>([]),
    [busy, setBusy] = useState(false),
    [start, setStart] = useState(""),
    [end, setEnd] = useState("");
  function loadSaved(saved: Job) {
    setJob(saved);
    setBusy(saved.status === "RUNNING");
    const q = saved.request;
    if (!q) return;
    setDataset(q.dataset);
    setStrategy(q.strategy);
    setAnalysis(q.analysis);
    setExecutionMode(q.execution_mode || "MARKET");
    setCapital(q.initial_capital);
    setCommission(q.commission * 100);
    setSlip(q.slippage_bps);
    setThreshold(q.threshold);
    setStart(q.start || "");
    setEnd(q.end || "");
  }
  useEffect(() => {
    get<{ id: string; name: string }[]>("datasets")
      .then(setDatasets)
      .catch((e) => notify(explain(String(e).replace(/^Error: /, ""))));
    get<Job[]>("backtests")
      .then(async (items) => {
        setHistory(items);
        if (items.length) {
          const saved = await get<Job>("backtests/" + items[0].id);
          loadSaved(saved);
        }
      })
      .catch((e) => notify(explain(String(e).replace(/^Error: /, ""))));
  }, [notify]);
  useEffect(() => {
    if (!job || job.status !== "RUNNING") return;
    const timer = setInterval(() => {
      get<Job>("backtests/" + job.id)
        .then((v) => {
          setJob(v);
          if (v.status !== "RUNNING") {
            setBusy(false);
            void get<Job[]>("backtests").then(setHistory);
            notify(
              v.status === "COMPLETED" ? "백테스트 완료" : v.error || v.status,
            );
          }
        })
        .catch(() => {});
    }, 1500);
    return () => clearInterval(timer);
  }, [job, notify]);
  async function run() {
    setBusy(true);
    try {
      setJob(
        await post<Job>("backtests", {
          dataset,
          strategy,
          analysis,
          execution_mode: executionMode,
          slippage_bps: slip,
          commission: commission / 100,
          initial_capital: capital,
          threshold,
          start: start || null,
          end: end || null,
        }),
      );
    } catch (e) {
      notify(explain(String(e).replace(/^Error: /, "")));
      setBusy(false);
    }
  }
  async function upload(file: File) {
    try {
      const r = await fetch("/api/datasets", {
        method: "POST",
        headers: {
          "X-Terminal-Client": "local",
          "Content-Type": "text/csv",
          "X-Dataset-Name": encodeURIComponent(file.name),
        },
        body: file,
      });
      const d = await r.json();
      if (!r.ok) throw Error(JSON.stringify(d.detail));
      setDatasets(await get("datasets"));
      setDataset(d.id);
      notify("CSV 검증 및 저장 완료");
    } catch (e) {
      notify(explain(String(e).replace(/^Error: /, "")));
    }
  }
  function download() {
    if (!job?.result) return;
    const a = document.createElement("a");
    a.href = URL.createObjectURL(
      new Blob([JSON.stringify(job.result, null, 2)], {
        type: "application/json",
      }),
    );
    a.download = "soxl-backtest-" + job.id + ".json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  return (
    <div className="page-stack">
      <div className="page-title">
        <div>
          <span className="eyebrow">전략 연구실</span>
          <h1>백테스트</h1>
          <p>비용 이후에도 남는 기대값이 있는지 검증합니다.</p>
        </div>
        <Badge tone="blue">
          <FlaskConical size={13} /> 실제 주문 없음
        </Badge>
      </div>
      <Panel
        title="백테스트 설정"
        subtitle={analysis === "laoer_comparison" ? "장기 보유 전용 · 전략별 지정가·종가 체결 근사 · 단타 위험 한도와 별도" : "동일한 전략·위험관리·체결 모델로 재현 가능한 실험"}
      >
        {!!history.length && (
          <div className="saved-experiments">
            <label>
              저장된 실험{" "}
              <select
                aria-label="저장된 실험"
                value={job?.id || ""}
                onChange={(e) => {
                  void get<Job>("backtests/" + e.target.value).then((v) => {
                    loadSaved(v);
                  });
                }}
              >
                <option value="" disabled>
                  실험 선택
                </option>
                {history.map((j) => (
                  <option key={j.id} value={j.id}>
                    {j.id.slice(0, 8)} · {ko(j.status)}
                  </option>
                ))}
              </select>
            </label>
            <span>페이지를 이동하거나 다시 열어도 결과가 유지됩니다.</span>
          </div>
        )}
        <div className="form-grid">
          <label>
            사용할 데이터
            <select
              value={dataset}
              onChange={(e) => setDataset(e.target.value)}
            >
              {datasets.map((d) => (
                <option key={d.id} value={d.id}>
                  {d.id === "synthetic"
                    ? "합성 데이터 · 12거래일 · 기능 확인용"
                    : d.name}
                </option>
              ))}
            </select>
          </label>
          <label style={analysis === "laoer_comparison" ? {display: "none"} : undefined}>
            전략
            <select
              value={strategy}
              disabled={["strategy_comparison", "advanced_comparison", "asset_comparison", "laoer_comparison"].includes(analysis)}
              onChange={(e) => setStrategy(e.target.value)}
            >
              {Object.entries(strategies).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </label>
          <label>
            분석 방식
            <select
              value={analysis}
              onChange={(e) => {
                setAnalysis(e.target.value);
                if (["strategy_comparison", "advanced_comparison", "asset_comparison", "laoer_comparison"].includes(e.target.value)) {
                  setStrategy("multifactor");
                  setExecutionMode("MARKET");
                }
              }}
            >
              <option value="single">단일 실행</option>
              <option value="strategy_comparison">
                개선 전략 12종 비교 · 같은 비용과 투자 한도
              </option>
              <option value="advanced_comparison">
                확장 전략 14종 비교 · 돌파·눌림목·장 후반
              </option>
              <option value="asset_comparison">
                SOXL·TQQQ 32개 후보 · 손실 우선 비교
              </option>
              <option value="laoer_comparison">무한매수 V4.0 · VR 실력공식 비교</option>
              <option value="execution_comparison">
                같은 신호로 체결 방식 3종 비교
              </option>
              <option value="sensitivity">체결 비용별 결과 비교</option>
              <option value="walk_forward">기간별 검증 + 최종 별도 평가</option>
            </select>
          </label>
          <label style={analysis === "laoer_comparison" ? {display: "none"} : undefined}>
            모의 체결 방식
            <select
              value={executionMode}
              disabled={["strategy_comparison", "advanced_comparison", "asset_comparison", "laoer_comparison"].includes(analysis)}
              onChange={(e) => setExecutionMode(e.target.value)}
            >
              {Object.entries(executionNames).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </label>
          <label>
            초기 자금 · 달러
            <input
              type="number"
              min="100"
              value={capital}
              onChange={(e) => setCapital(+e.target.value)}
            />
          </label>
          <label>
            매수·매도 각각 수수료 · %
            <input
              type="number"
              step="0.01"
              min="0.001"
              value={commission}
              onChange={(e) => setCommission(+e.target.value)}
            />
          </label>
          <label>
            체결 가격 차이 · bp (0.01%)
            <input
              type="number"
              min="0"
              max="100"
              value={slip}
              onChange={(e) => setSlip(+e.target.value)}
            />
          </label>
          <label>
            {analysis === "laoer_comparison" ? "진입 점수 · 이 비교에서는 사용하지 않음" : "진입 최소 점수 · 10점 만점"}
            <input
              type="number"
              min={strategy === "directional" ? "5.1" : "0"}
              max={strategy === "directional" ? "9.9" : "10"}
              step="0.1"
              value={threshold}
              disabled={analysis === "laoer_comparison"}
              onChange={(e) => setThreshold(+e.target.value)}
            />
          </label>
          <label>
            시작일 · UTC
            <input
              type="date"
              value={start}
              onChange={(e) => setStart(e.target.value)}
            />
          </label>
          <label>
            종료일 · UTC
            <input
              type="date"
              value={end}
              onChange={(e) => setEnd(e.target.value)}
            />
          </label>
        </div>
        <div className="form-footer">
          <label className="button secondary">
            <Upload size={15} /> CSV 가져오기
            <input
              className="file-input"
              type="file"
              accept=".csv"
              onChange={(e) => {
                const f = e.target.files?.[0];
                if (f) void upload(f);
              }}
            />
          </label>
          <span className="muted small">
            UTC 봉 종료 시각 · SOXL 연구 6종목 / TQQQ 비교 10종목 · 최대 12 MB
          </span>
          <button
            className="primary"
            disabled={busy}
            onClick={() => void run()}
          >
            <Play size={15} />
            {busy ? "분석 중…" : "백테스트 실행"}
          </button>
          {job?.result && (
            <button onClick={download}>
              <Download size={15} />
              결과 저장
            </button>
          )}
        </div>
      </Panel>
      {job?.result ? (
        <Result r={job.result} />
      ) : (
        <Panel title="분석 결과">
          <Empty
            text={
              busy
                ? "별도 분석 프로세스에서 실행 중입니다. 터미널은 계속 동작합니다."
                : "실험을 실행하면 성과·비용·통계적 근거를 확인할 수 있습니다."
            }
          />
        </Panel>
      )}
    </div>
  );
}
