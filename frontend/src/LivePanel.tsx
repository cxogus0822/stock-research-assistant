import { useEffect, useRef, useState } from "react";
import { Shield, OctagonAlert, X } from "lucide-react";
import type { LiveLimits, State } from "./types";
import { get, money, number, post, strategies } from "./api";
import { Badge, Card, Empty, Panel } from "./components";
import { ko } from "./ko";

const messages: Record<string, string> = {
  LIVE_LIMITS_INVALID:
    "주문 한도는 예산 이내, 하루 손실 기준은 예산의 2% 이내로 입력하세요.",
  LIVE_ACCOUNT_NOT_READY: "계좌 연결 확인 중입니다. 잠시 후 다시 확인하세요.",
  LIVE_SYNC_STALE: "계좌 정보가 오래되었습니다. 새로 확인하세요.",
  LIVE_ALREADY_ARMED: "이미 실거래가 실행 중입니다.",
  LIVE_REVIEW_EXPIRED:
    "확인 시간이 지났거나 사용된 확인입니다. 설정을 다시 검토하세요.",
  LIVE_REVIEW_CHANGED: "계좌 또는 설정이 변경되었습니다. 다시 검토하세요.",
  LIVE_REVIEW_INTERRUPTED: "정지 요청이 있어 시작하지 않았습니다.",
  LIVE_ACCOUNT_CONFIRMATION_MISMATCH: "계좌 끝 네 자리가 일치하지 않습니다.",
  LIVE_CONFIRMATION_REQUIRED: "계좌와 확인 문구, 위험 확인을 모두 입력하세요.",
  LIVE_INSUFFICIENT_USD: "사용 예산보다 달러 주문 가능 금액이 적습니다.",
  LIVE_HOLDINGS_MISMATCH:
    "토스 보유 수량과 프로그램 장부가 다릅니다. 토스 앱에서 SOXL 보유 내역을 확인하세요.",
  LIVE_EXTERNAL_SOXL_ORDER:
    "프로그램 밖에서 낸 SOXL 미체결 주문이 있습니다. 토스 앱에서 확인하세요.",
  LIVE_ORDER_UNKNOWN:
    "주문 접수 여부가 불확실합니다. 재주문을 막았습니다. 토스 앱에서 주문 내역을 확인하세요.",
  LIVE_RECONCILIATION_REQUIRED:
    "미체결 주문 또는 미확정 비용이 있습니다. 계좌 확인이 끝나야 시작할 수 있습니다.",
  LIVE_FLAT_REQUIRED_FOR_LIMIT_CHANGE:
    "보유 중에는 기존 실거래 설정을 유지해야 합니다.",
  LIVE_DAILY_HALTED: "오늘 손실 한도에 도달하여 신규 매수를 중단했습니다.",
  LIVE_BELOW_ONE_SHARE:
    "위험 한도 안에서 1주를 살 수 없어 대기합니다. 소수점 매매는 지원하지 않습니다.",
  LIVE_FEES_PENDING: "실제 수수료 확정 전입니다. 신규 매수를 보류합니다.",
  LIVE_WAITING_SIGNAL: "매수 조건을 기다리고 있습니다.",
  LIVE_WAITING_CANDLES: "전략 판단에 필요한 완료된 1분봉을 기다립니다.",
  LIVE_SPREAD_TOO_WIDE: "매수·매도 호가 차이가 커 주문을 보류합니다.",
  LIVE_CANCEL_UNKNOWN: "취소 접수 여부가 불확실합니다. 토스 앱에서 확인하세요.",
  LIVE_CANCEL_REJECTED:
    "취소가 거절되었습니다. 원주문은 체결될 수 있으므로 토스 앱에서 확인하세요.",
  LIVE_SYNC_FAILED: "실제 계좌 조회에 실패하여 자동매매를 정지했습니다.",
  LIVE_USER_STOP: "사용자가 실거래를 정지했습니다.",
  LIVE_PROCESS_STOPPED: "실거래 프로세스가 종료되었습니다.",
  LIVE_SESSION_EXPIRED:
    "미국 거래일이 바뀌어 정지했습니다. 당일 설정을 다시 확인하세요.",
  LIVE_REVIEW_REQUIRED: "실거래 시작 확인이 필요합니다.",
  LIVE_SELLABLE_MISMATCH:
    "매도 가능 수량이 장부보다 적습니다. 토스 계좌를 확인하세요.",
  LIVE_COMMISSION_UNAVAILABLE: "적용 수수료를 확인할 수 없어 정지했습니다.",
  LIVE_WORKER_ERROR:
    "실거래 처리 오류로 정지했습니다. 계좌와 주문 상태를 확인하세요.",
  LIVE_ACCOUNT_CHANGED: "연결 계좌가 기존 실거래 장부와 다릅니다.",
  LIVE_UNKNOWN_BROKER_STATUS:
    "확인되지 않은 주문 상태입니다. 토스 앱에서 확인하세요.",
  LIVE_NOT_AUTHORIZED: "실거래 실행 조건이 충족되지 않아 주문을 차단했습니다.",
  STALE_CLOSED_BAR: "최신 완료 봉을 기다립니다.",
  STALE_ORDERBOOK: "최신 호가를 기다립니다.",
  MARKET_CLOSED: "미국 정규장이 열려야 실거래를 시작할 수 있습니다.",
  COMMAND_EXPIRED: "요청 처리 시간이 지났습니다. 현재 상태를 확인하세요.",
  ENGINE_OFFLINE: "자동매매 프로세스가 응답하지 않습니다.",
};
export function liveMessage(code: string | null | undefined) {
  if (!code) return "없음";
  return (
    messages[code] ||
    (ko(code) !== code ? ko(code) : `확인이 필요합니다 (${code})`)
  );
}
type Review = {
  token: string;
  account_mask: string;
  limits: LiveLimits;
  available_usd: number;
};

export default function LivePanel({
  s,
  connected,
}: {
  s: State;
  connected: boolean;
}) {
  const l = s.live;
  const [limits, setLimits] = useState<LiveLimits>(
    l?.limits || {
      budget_usd: 500,
      max_order_usd: 100,
      max_daily_loss_usd: 5,
      max_shares: 1,
      max_entries: 3,
      strategy: "multifactor",
    },
  );
  const [review, setReview] = useState<Review | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (review && dialog.current && !dialog.current.open)
      dialog.current.showModal();
  }, [review]);
  const [last4, setLast4] = useState("");
  const [phrase, setPhrase] = useState("");
  const [ack, setAck] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const available =
    connected && s.engine_online && l?.worker_online && l.available;
  const pending =
    l?.orders.filter(
      (o) => !["FILLED", "CANCELLED", "REJECTED"].includes(o.status),
    ) || [];
  async function run(path: string, body: object) {
    setBusy(true);
    setMessage("");
    try {
      const r = await post<{ id: string }>(path, {
        id: crypto.randomUUID(),
        ...body,
      });
      for (let i = 0; i < 80; i++) {
        await new Promise((resolve) => setTimeout(resolve, 500));
        const status = await get<{ status: string; result: string }>(
          "control/" + r.id,
        );
        if (status.status === "APPLIED") {
          setMessage(
            "요청이 적용되었습니다. 아래 계좌와 주문 상태를 확인하세요.",
          );
          return;
        }
        if (status.status === "FAILED") throw Error(status.result);
      }
      setMessage(
        "응답이 지연되고 있습니다. 중복 요청하지 말고 상태를 확인하세요.",
      );
    } catch (e) {
      setMessage(liveMessage(String(e).replace(/^Error: /, "")));
    } finally {
      setBusy(false);
    }
  }
  async function prepare() {
    setBusy(true);
    setMessage("");
    try {
      if (
        limits.max_order_usd > limits.budget_usd ||
        limits.max_daily_loss_usd > limits.budget_usd * 0.02
      )
        throw Error("LIVE_LIMITS_INVALID");
      setReview(await post<Review>("live/review", limits));
      setLast4("");
      setPhrase("");
      setAck(false);
    } catch (e) {
      setMessage(liveMessage(String(e).replace(/^Error: /, "")));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="page-stack live-page">
      <div className="page-title">
        <div>
          <span className="eyebrow">실제 토스 계좌 · 미국 달러 기준</span>
          <h1>실거래 관리</h1>
          <p>SOXL 자동매매 · 정규장 · 지정가 · 정수 주식</p>
        </div>
        <Badge tone={l?.armed ? "red" : "muted"}>
          {l?.armed
            ? l.paused
              ? "신규 매수 일시정지"
              : "실거래 실행 중"
            : "실거래 꺼짐"}
        </Badge>
      </div>
      <div className="live-intro">
        <Shield size={24} />
        <div>
          <h2>
            {l?.armed
              ? "실제 돈으로 주문하는 중입니다"
              : "설정을 확인하고 직접 시작하세요"}
          </h2>
          <p>
            입금만으로 시작되지 않습니다. 달러 주문 가능 금액과 사용할 예산을
            확인하세요. 원화 환전은 이 프로그램에서 실행하지 않습니다.
          </p>
          <p>
            현재 입력값은 예시이며 투자 권고가 아닙니다. 매수 신호가 없거나 위험
            한도 안에서 1주를 살 수 없으면 대기합니다.
          </p>
        </div>
      </div>
      <div className="stats-grid">
        <Card
          label="실제 달러 주문 가능"
          value={money(l?.available_usd)}
          detail={l?.account_mask || "계좌 확인 중"}
        />
        <Card
          label="실제 SOXL 보유"
          value={
            l?.actual_quantity == null
              ? "—"
              : `${number(l.actual_quantity, 0)}주`
          }
          detail={`프로그램 관리 수량 ${l?.quantity || 0}주`}
        />
        <Card
          label="프로그램 오늘 손익"
          value={money(l?.daily_pnl, true)}
          detail={
            l?.fees_pending
              ? "일부 비용 추정 · 확정 대기"
              : "프로그램 주문만 집계"
          }
        />
        <Card
          label="미체결·확인 중"
          value={`${pending.length}건`}
          detail={`오늘 매수 요청 ${l?.daily_entries || 0}회`}
        />
      </div>
      {(!available || l?.last_error || l?.block || message) && (
        <div className="live-status" role="status">
          <OctagonAlert size={19} />
          <div>
            {message ||
              (!available
                ? "계좌 연결과 실거래 프로세스를 확인하세요."
                : liveMessage(l?.last_error || l?.block))}
            {l?.last_error && (
              <p>
                안전 정지 후에는 자동으로 재개하지 않습니다. 토스 앱의 실제
                주문·보유 내역을 먼저 확인하세요.
              </p>
            )}
          </div>
        </div>
      )}
      <div className="two-col">
        <Panel
          title="실거래 사용 한도"
          subtitle="모의매매 자금과 완전히 별개입니다. 수수료를 포함해 더 작은 한도를 적용합니다."
        >
          <form
            className="live-form"
            onSubmit={(e) => {
              e.preventDefault();
              void prepare();
            }}
          >
            <label>
              사용할 예산 (달러)
              <input
                type="number"
                min="1"
                max="10000"
                step="0.01"
                required
                value={limits.budget_usd}
                disabled={l?.armed || busy}
                onChange={(e) =>
                  setLimits({ ...limits, budget_usd: +e.target.value })
                }
              />
            </label>
            <label>
              주문당 최대 금액 (달러)
              <input
                type="number"
                min="1"
                max="2000"
                step="0.01"
                required
                value={limits.max_order_usd}
                disabled={l?.armed || busy}
                onChange={(e) =>
                  setLimits({ ...limits, max_order_usd: +e.target.value })
                }
              />
            </label>
            <label>
              하루 손실 정지 기준 (달러)
              <input
                type="number"
                min="0.01"
                max={Math.min(200, limits.budget_usd * 0.02)}
                step="0.01"
                required
                value={limits.max_daily_loss_usd}
                disabled={l?.armed || busy}
                onChange={(e) =>
                  setLimits({ ...limits, max_daily_loss_usd: +e.target.value })
                }
              />
              <small>예산의 2% 이하 · 손실 상한을 보장하지 않습니다.</small>
            </label>
            <label>
              한 번에 최대 수량 (주)
              <input
                type="number"
                min="1"
                max="20"
                required
                value={limits.max_shares}
                disabled={l?.armed || busy}
                onChange={(e) =>
                  setLimits({ ...limits, max_shares: +e.target.value })
                }
              />
            </label>
            <label>
              하루 최대 매수 요청 (회)
              <input
                type="number"
                min="1"
                max="5"
                required
                value={limits.max_entries}
                disabled={l?.armed || busy}
                onChange={(e) =>
                  setLimits({ ...limits, max_entries: +e.target.value })
                }
              />
            </label>
            <label>
              실거래 전략
              <select
                value={limits.strategy}
                disabled={l?.armed || busy}
                onChange={(e) =>
                  setLimits({ ...limits, strategy: e.target.value })
                }
              >
                {Object.entries(strategies)
                  .filter(([key]) => key !== "directional")
                  .map(([key, value]) => (
                    <option key={key} value={key}>
                      {value}
                    </option>
                  ))}
              </select>
            </label>
            <p className="live-form-note">
              투자 비중 {number(s.config.max_position_pct * 100, 0)}% · 거래당
              위험 {number(s.config.max_risk_per_trade * 100, 1)}% · 손절 기준{" "}
              {number(s.config.stop_loss_pct * 100, 1)}%. 완료된 1분봉으로
              판단하므로 급변·미체결 시 손실이 기준을 넘을 수 있습니다.
            </p>
            <button
              className="primary"
              type="submit"
              disabled={!available || busy || l?.armed}
            >
              설정 검토하기
            </button>
          </form>
        </Panel>
        <Panel
          title="실거래 제어"
          subtitle={
            l?.sync_at
              ? `계좌 확인 ${new Date(l.sync_at).toLocaleTimeString("ko-KR")}`
              : "계좌 조회 대기"
          }
        >
          <div className="live-actions">
            <p>
              <b>신규 매수 일시정지</b>는 기존 보유분의 자동 매도 판단을
              유지합니다. <b>실거래 정지</b>는 매도 판단도 멈추며 보유 주식을
              그대로 둡니다.
            </p>
            <button
              disabled={!available || busy || !l?.armed}
              onClick={() =>
                void run("live/control", {
                  action: l?.paused ? "live_resume" : "live_pause",
                })
              }
            >
              {l?.paused ? "신규 매수 재개" : "신규 매수 일시정지"}
            </button>
            <button
              disabled={!available || busy || !pending.length}
              onClick={() => {
                if (
                  window.confirm(
                    "프로그램이 낸 실제 미체결 주문의 취소를 요청하고 신규 매수를 일시정지합니다. 이미 체결된 수량은 유지됩니다.",
                  )
                )
                  void run("live/control", {
                    action: "live_cancel",
                    confirmation: "CONFIRM",
                  });
              }}
            >
              실제 미체결 취소 요청
            </button>
            <button
              className="danger"
              disabled={!available || busy || (!l?.armed && !pending.length)}
              onClick={() => {
                if (
                  window.confirm(
                    "실거래 자동 주문을 정지하고 프로그램 미체결 취소를 요청합니다. 보유 주식은 매도하지 않으며 자동 손절도 멈춥니다.",
                  )
                )
                  void run("live/control", {
                    action: "live_stop",
                    confirmation: "CONFIRM",
                  });
              }}
            >
              실거래 정지 · 보유 유지
            </button>
            <button
              disabled={!available || busy}
              onClick={() => void run("live/control", { action: "live_sync" })}
            >
              계좌 다시 확인
            </button>
            <p>
              취소 요청과 취소 완료는 다릅니다. 결과가 불확실하면 토스 앱에서
              확인하세요. 프로그램 재시작·연결 장애·미국 거래일 변경 후에는 다시
              시작 확인이 필요합니다.
            </p>
            <p>
              이 화면의 손익은 프로그램 주문만 집계합니다. 다른 SOXL 주문이나
              보유분이 있으면 자동매매가 차단됩니다.
            </p>
          </div>
        </Panel>
      </div>
      <Panel
        title="실제 주문 내역"
        subtitle="브로커 조회로 확인한 체결 수량 · 취소 접수 후에도 체결될 수 있습니다."
      >
        {l?.orders.length ? (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>요청 시각</th>
                  <th>구분</th>
                  <th>수량 / 체결</th>
                  <th>지정가</th>
                  <th>평균 체결가</th>
                  <th>상태</th>
                </tr>
              </thead>
              <tbody>
                {[...l.orders].reverse().map((o) => (
                  <tr key={o.id}>
                    <td>{new Date(o.created).toLocaleString("ko-KR")}</td>
                    <td>{ko(o.side)}</td>
                    <td>
                      {o.quantity} / {o.filled}주
                    </td>
                    <td>{money(o.limit_price)}</td>
                    <td>{o.filled ? money(o.average_fill) : "—"}</td>
                    <td>
                      {ko(o.status)}
                      {o.cancel_error && (
                        <small className="negative">
                          {liveMessage(o.cancel_error)}
                        </small>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty text="아직 실제 주문이 없습니다. 설정 검토만으로는 주문하지 않습니다." />
        )}
      </Panel>
      {review && (
        <dialog
          ref={dialog}
          onCancel={() => setReview(null)}
          className="confirm-modal live-review"
          role="dialog"
          aria-modal="true"
          aria-labelledby="live-review-title"
        >
          <button
            className="icon-button live-close"
            aria-label="시작 확인 닫기"
            onClick={() => setReview(null)}
          >
            <X size={20} />
          </button>
          <span className="eyebrow negative">마지막 확인 · 2분 후 만료</span>
          <h2 id="live-review-title">실제 돈으로 자동매매 시작</h2>
          <p>
            계좌 <b>{review.account_mask}</b> · SOXL ·{" "}
            {strategies[review.limits.strategy]}
          </p>
          <div className="facts">
            <div>
              <span>사용 예산</span>
              <b>{money(review.limits.budget_usd)}</b>
            </div>
            <div>
              <span>주문 한도</span>
              <b>
                {money(review.limits.max_order_usd)} /{" "}
                {review.limits.max_shares}주
              </b>
            </div>
            <div>
              <span>하루 손실 정지 기준</span>
              <b>{money(review.limits.max_daily_loss_usd)}</b>
            </div>
            <div>
              <span>최대 매수 요청</span>
              <b>하루 {review.limits.max_entries}회</b>
            </div>
          </div>
          <p>
            승인한 당일 정규장에 전략이 자동으로 매수·매도합니다. 지정가는
            체결을 보장하지 않으며 원금 손실이 발생할 수 있습니다. 실거래 체결
            검증은 아직 수행되지 않았습니다.
          </p>
          <label>
            계좌번호 끝 네 자리
            <input
              autoComplete="off"
              inputMode="numeric"
              maxLength={4}
              value={last4}
              onChange={(e) => setLast4(e.target.value.replace(/\D/g, ""))}
            />
          </label>
          <label>
            아래 문구를 그대로 입력하세요
            <strong>실제 돈으로 거래합니다</strong>
            <input
              autoComplete="off"
              value={phrase}
              onChange={(e) => setPhrase(e.target.value)}
            />
          </label>
          <label className="live-checkbox">
            <input
              type="checkbox"
              checked={ack}
              onChange={(e) => setAck(e.target.checked)}
            />
            <span>
              설정과 원금 손실 위험, 정지 시 보유 주식이 유지됨을 확인했습니다.
            </span>
          </label>
          <button
            className="danger"
            disabled={
              busy ||
              !ack ||
              last4.length !== 4 ||
              phrase !== "실제 돈으로 거래합니다"
            }
            onClick={() => {
              setReview(null);
              void run("live/arm", {
                token: review.token,
                account_last4: last4,
                confirmation: phrase,
                acknowledge_risk: ack,
              });
            }}
          >
            확인한 설정으로 실거래 시작
          </button>
          <button onClick={() => setReview(null)}>돌아가기</button>
        </dialog>
      )}
    </div>
  );
}
