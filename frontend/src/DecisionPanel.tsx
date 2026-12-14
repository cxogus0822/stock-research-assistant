import { useState } from "react";
import type { State } from "./types";
import { Panel, Badge } from "./components";
import { clock, get, money, number, post } from "./api";
import { ko, explain } from "./ko";
import "./decision.css";

export const executionNames: Record<string, string> = {
  MARKET: "시장가 모의체결",
  LIMIT_PASSIVE: "대기 지정가",
  LIMIT_AGGRESSIVE: "즉시체결 지향 지정가",
};
export default function DecisionPanel({ s }: { s: State }) {
  const d = s.decision,
    m = s.microstructure,
    [message, setMessage] = useState(""),
    [busy, setBusy] = useState(false);
  const active = s.strategy === "directional";
  const recentLive = s.live?.orders.at(-1),
    recentFill = s.fills.at(-1);
  const unavailable =
    !s.engine_online ||
    s.position.quantity > 0 ||
    s.orders.some(
      (o) => !["FILLED", "CANCELLED", "REJECTED"].includes(o.status),
    );
  async function change(payload: object) {
    setBusy(true);
    try {
      const r = await post<{ id: string }>("control", payload);
      let done = false;
      for (let n = 0; n < 20; n++) {
        await new Promise((resolve) => setTimeout(resolve, 300));
        const c = await get<{ status: string; result: string }>(
          "control/" + r.id,
        );
        if (c.status !== "PENDING") {
          setMessage(
            c.status === "APPLIED"
              ? "모의매매 설정을 반영했습니다."
              : explain(c.result),
          );
          done = true;
          break;
        }
      }
      if (!done)
        setMessage("설정 반영을 기다리는 중입니다. 현재 표시를 확인하세요.");
    } catch (e) {
      setMessage(explain(String(e).replace(/^Error: /, "")));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Panel
      title="SOXL 방향 판단과 체결 비용"
      subtitle="완료된 1분봉에서 판단 · 호가·체결 흐름은 수신할 때 갱신"
      extra={
        <Badge tone={active ? "blue" : "muted"}>
          {active ? "모의매매 적용 중" : "비교 관찰 중"}
        </Badge>
      }
    >
      <div className="decision-panel">
        <div className="decision-lead">
          <div>
            <span className="eyebrow">새 방향 모델</span>
            <strong
              className={
                d?.blocked
                  ? "decision-amber"
                  : d?.signal === "BUY"
                    ? "positive"
                    : d?.signal === "SELL"
                      ? "negative"
                      : ""
              }
            >
              {d?.blocked ? "주문 차단" : ko(d?.signal || "WAIT")}
            </strong>
            <span>
              {d?.timestamp
                ? `${clock(d.timestamp)} 판단 · ${ko(d.regime)}`
                : "시장 데이터 수신 대기"}
            </span>
          </div>
          <div className="decision-scores">
            <b>
              매수{" "}
              {d?.buy_score == null ? "—" : number(d.buy_score * 100, 1) + "%"}
            </b>
            <b>
              매도{" "}
              {d?.sell_score == null
                ? "—"
                : number(d.sell_score * 100, 1) + "%"}
            </b>
            <small>방향 점수이며 실제 성공 확률이 아닙니다.</small>
          </div>
        </div>
        <div className="decision-costs">
          <div>
            <span>가정한 움직임</span>
            <b>{number(d?.expected_move_bps)} bp</b>
            <small>최근 5분 움직임 기반</small>
          </div>
          <div>
            <span>예상 왕복 비용</span>
            <b>{number(d?.estimated_cost_bps)} bp</b>
            <small>수수료 + 스프레드 + 체결 차이</small>
          </div>
          <div>
            <span>비용 차감 후 여유</span>
            <b className={(d?.edge_bps || 0) > 0 ? "positive" : "negative"}>
              {number(d?.edge_bps)} bp
            </b>
            <small>보정된 수익 예측 아님</small>
          </div>
          <div>
            <span>주문 포함 최대 노출</span>
            <b>{number(s.risk.projected_quantity, 0)}주</b>
            <small>
              보유 {s.position.quantity} + 대기{" "}
              {s.risk.pending_buy_quantity || 0}주
            </small>
          </div>
        </div>
        <ul className="decision-reasons">
          {s.ws_status !== "CONNECTED" && (
            <li className="decision-amber">
              시세 연결이 끊겨 있습니다. 최신 데이터가 연결되어야 새 판단이
              가능합니다.
            </li>
          )}
          {(
            d?.reasons || ["6개 종목의 당일 연속 1분봉 21개가 필요합니다."]
          ).map((r, i) => (
            <li key={i}>{r}</li>
          ))}
          {d?.blocked && <li className="decision-amber">{ko(d.blocked)}</li>}
        </ul>
        <div className="decision-strip" aria-label="최근 60개 방향 판단">
          {s.decision_history?.map((x, i) => (
            <span
              key={x.timestamp + ":" + i}
              className={x.blocked ? "blocked" : x.signal.toLowerCase()}
              title={`${clock(x.timestamp)} · ${x.blocked ? ko(x.blocked) : ko(x.signal)}\n${x.reasons.join("\n")}`}
            >
              {x.blocked
                ? "!"
                : x.signal === "BUY"
                  ? "매"
                  : x.signal === "SELL"
                    ? "도"
                    : "·"}
            </span>
          ))}
        </div>
        <p className="tiny muted">
          최근 60개 판단 · 초록 매수 / 빨강 매도 / 회색 관망 / 주황 위험 차단 ·
          관찰 중인 모델의 신호는 현재 전략 주문과 다를 수 있습니다.
        </p>
        <details>
          <summary>호가·체결 추정치와 종목별 근거 보기</summary>
          <div className="decision-costs">
            <div>
              <span>현재 매수 / 매도 호가</span>
              <b>
                {money(m?.bid)} / {money(m?.ask)}
              </b>
              <small>
                {m?.quote_valid ? "유효한 수신 호가" : "최신 호가 없음"}
              </small>
            </div>
            <div>
              <span>매수 / 매도 잔량</span>
              <b>
                {number(m?.bid_size, 0)} / {number(m?.ask_size, 0)}
              </b>
            </div>
            <div>
              <span>현재 스프레드</span>
              <b>{number(m?.spread_bps)} bp</b>
            </div>
            <div>
              <span>추정 순매수 체결량 · 60초</span>
              <b>{number(m?.estimated_cvd, 0)}</b>
              <small>
                분류 가능량{" "}
                {m?.flow_coverage == null
                  ? "—"
                  : number(m.flow_coverage * 100, 0) + "%"}{" "}
                · 실제 매수/매도 구분 아님
              </small>
            </div>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>호가 깊이</th>
                  <th>매수 잔량</th>
                  <th>매도 잔량</th>
                  <th>잔량 불균형</th>
                </tr>
              </thead>
              <tbody>
                {[1, 3, 5].map((n) => {
                  const x = m?.depth?.[String(n)];
                  return (
                    <tr key={n}>
                      <td>상위 {n}단계</td>
                      <td>{number(x?.bid, 0)}</td>
                      <td>{number(x?.ask, 0)}</td>
                      <td>
                        {x?.available
                          ? number(x.imbalance)
                          : "미제공 / 표본 부족"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>종목</th>
                  <th>1분</th>
                  <th>5분</th>
                  <th>15분</th>
                  <th>VWAP 거리</th>
                  <th>거래량</th>
                  <th>변동성</th>
                </tr>
              </thead>
              <tbody>
                {["SOXL", "SMH", "NVDA", "QQQ", "AMD", "AVGO"].map((symbol) => {
                  const f = d?.context[symbol];
                  return (
                    <tr key={symbol}>
                      <td>{symbol}</td>
                      {[
                        "return_1m",
                        "return_5m",
                        "return_15m",
                        "vwap_position",
                        "volume",
                        "volatility",
                      ].map((k) => (
                        <td key={k}>
                          {number(f?.[k], k === "volume" ? 0 : 2)}
                          {k === "volume" ? "" : "%"}
                        </td>
                      ))}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="tiny muted">
            호가 수신 지연 {number(m?.data_latency_ms, 0)}ms · 특성 계산{" "}
            {number(d?.latency.feature_ms)}ms · 전체 판단{" "}
            {number(d?.latency.decision_ms)}ms · 위험 검사{" "}
            {number(d?.latency.risk_ms)}ms
          </p>
          <p className="tiny muted">
            최근 모의체결 대기 {number(recentFill?.fill_delay_ms, 0)}ms · 실제
            주문 제출~응답 {number(recentLive?.broker_response_ms, 0)}ms · 첫
            실제 체결 확인까지{" "}
            {number(recentLive?.fill_observation_delay_ms, 0)}ms (조회 지연
            포함, 거래소 처리시간과 다름)
          </p>
          <p className="tiny muted">
            미제공 잔량은 만들지 않습니다. 체결 흐름은 호가·틱 규칙으로 추정하며
            재연결 시 초기화됩니다.
          </p>
        </details>
        <div className="decision-controls">
          <label>
            모의매매 체결 방식{" "}
            <select
              aria-label="모의매매 체결 방식"
              disabled={unavailable || busy}
              value={s.execution_mode || "MARKET"}
              onChange={(e) =>
                void change({
                  action: "execution_mode",
                  execution_mode: e.target.value,
                })
              }
            >
              {Object.entries(executionNames).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </label>
          {!active && (
            <button
              disabled={unavailable || busy}
              onClick={() =>
                void change({ action: "strategy", strategy: "directional" })
              }
            >
              새 방향 모델로 모의매매
            </button>
          )}
          <span className="tiny muted">
            보유·대기 주문이 없을 때 변경 가능 · 실거래 설정과 별개
          </span>
        </div>
        {message && <p role="status">{message}</p>}
      </div>
    </Panel>
  );
}
