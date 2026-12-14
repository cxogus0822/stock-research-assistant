import { ko, explain } from "./ko";
import { strategies } from "./api";
import { useEffect, useRef } from "react";
import type { ReactNode } from "react";
import { X, ShieldAlert } from "lucide-react";
import type { State, Order, Trade } from "./types";
import { clock, money, number } from "./api";
export function Badge({
  children,
  tone = "muted",
}: {
  children: ReactNode;
  tone?: string;
}) {
  return (
    <span className={"badge " + tone}>
      <i />
      {children}
    </span>
  );
}
export function Card({
  label,
  value,
  detail,
  tone = "",
  children,
}: {
  label: string;
  value: ReactNode;
  detail?: ReactNode;
  tone?: string;
  children?: ReactNode;
}) {
  return (
    <section className="metric">
      <span className="eyebrow">{label}</span>
      <strong className={tone}>{value}</strong>
      <span className="metric-detail">{detail}</span>
      {children}
    </section>
  );
}
export function Panel({
  title,
  subtitle,
  extra,
  children,
  className = "",
}: {
  title: string;
  subtitle?: string;
  extra?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={"panel " + className}>
      <div className="panel-head">
        <div>
          <h2>{title}</h2>
          {subtitle && <span className="muted small">{subtitle}</span>}
        </div>
        {extra}
      </div>
      {children}
    </section>
  );
}
export function Empty({ text = "아직 기록이 없습니다." }: { text?: string }) {
  return (
    <div className="empty">
      <span>—</span>
      {text}
    </div>
  );
}
export function Gauge({
  label,
  value,
  max,
  suffix = "%",
  danger = false,
}: {
  label: string;
  value: number;
  max: number;
  suffix?: string;
  danger?: boolean;
}) {
  const ratio = value / max;
  return (
    <div className="gauge">
      <div>
        <span>{label}</span>
        <b className={danger || ratio >= 0.85 ? "negative" : ""}>
          {number(value, suffix === "%" ? 2 : 0)}
          <span className="muted">
            {" "}
            / {number(max, suffix === "%" ? 1 : 0)}
            {suffix}
          </span>
        </b>
      </div>
      <div className="gauge-track">
        <span
          style={{
            width: `${Math.min(100, ratio * 100)}%`,
            background:
              danger || ratio >= 0.85
                ? "var(--red)"
                : ratio > 0.6
                  ? "var(--amber)"
                  : "var(--green)",
          }}
        />
      </div>
    </div>
  );
}
export function PositionTable({ s }: { s: State }) {
  const p = s.position,
    q = s.quotes.SOXL;
  return !p.quantity ? (
    <Empty text="보유 포지션 없음 · 진입 조건을 기다리고 있습니다." />
  ) : (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {[
              "종목",
              "수량",
              "평균 매수가",
              "현재가",
              "평가금액",
              "평가손익",
              "수익률",
              "투자 비중",
              "전략",
            ].map((x) => (
              <th key={x}>{x}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>
              <b className="ticker">SOXL</b>
              <small>미국 반도체 지수 3배 ETF</small>
            </td>
            <td>
              {number(p.quantity, 0)} <span className="muted">주</span>
            </td>
            <td>{money(p.average_price)}</td>
            <td>{money(q?.price)}</td>
            <td>{money(s.account.invested)}</td>
            <td className={s.account.unrealized >= 0 ? "positive" : "negative"}>
              {money(s.account.unrealized, true)}
            </td>
            <td>
              {number(
                (s.account.unrealized / (p.quantity * p.average_price)) * 100,
              )}
              %
            </td>
            <td>{number(s.risk.position_pct)}%</td>
            <td>{strategies[p.strategy] || p.strategy}</td>
          </tr>
        </tbody>
      </table>
    </div>
  );
}
export function OrderTable({ orders }: { orders: Order[] }) {
  return !orders.length ? (
    <Empty text="미체결 또는 제출된 주문이 없습니다." />
  ) : (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {[
              "시각 · 미국 동부",
              "종목",
              "매매 구분",
              "주문 방식",
              "수량",
              "체결 수량",
              "평균 체결가",
              "처리 상태",
              "전략",
              "주문 식별번호",
              "운영 모드",
            ].map((x) => (
              <th key={x}>{x}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {orders
            .slice()
            .reverse()
            .map((o) => (
              <tr key={o.id}>
                <td>{clock(o.created)}</td>
                <td>
                  <b>SOXL</b>
                </td>
                <td className={o.side === "BUY" ? "positive" : "negative"}>
                  {ko(o.side)}
                </td>
                <td>{ko(o.type)}</td>
                <td>{o.quantity}</td>
                <td>{o.filled}</td>
                <td>{o.average_fill ? money(o.average_fill) : "—"}</td>
                <td>
                  <Badge
                    tone={
                      o.status === "FILLED"
                        ? "green"
                        : o.status === "UNKNOWN"
                          ? "red"
                          : "muted"
                    }
                  >
                    {ko(o.status)}
                  </Badge>
                </td>
                <td>{strategies[o.strategy] || o.strategy}</td>
                <td title={o.client_order_id}>
                  {o.client_order_id.slice(0, 8)}…
                </td>
                <td>모의매매</td>
              </tr>
            ))}
        </tbody>
      </table>
    </div>
  );
}
export function TradeTable({ trades }: { trades: Trade[] }) {
  return !trades.length ? (
    <Empty text="청산된 거래가 없습니다. 결과를 만들기 위해 주문하지 않습니다." />
  ) : (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {[
              "청산 시각 · 미국 동부",
              "전략",
              "수량",
              "매수가",
              "매도가",
              "비용 전 손익",
              "수수료",
              "체결 가격 차이",
              "순손익",
              "보유 시간",
              "매도 이유",
            ].map((x) => (
              <th key={x}>{x}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {trades
            .slice()
            .reverse()
            .map((t) => (
              <tr key={t.id}>
                <td title={t.exit_time}>{clock(t.exit_time)}</td>
                <td>{strategies[t.strategy] || t.strategy}</td>
                <td>{t.quantity}</td>
                <td>{money(t.entry)}</td>
                <td>{money(t.exit)}</td>
                <td>{money(t.gross_pnl, true)}</td>
                <td>{money(t.fees)}</td>
                <td>{money(t.slippage)}</td>
                <td className={t.net_pnl >= 0 ? "positive" : "negative"}>
                  {money(t.net_pnl, true)}
                </td>
                <td>{number(t.holding_minutes, 0)}분</td>
                <td
                  className="reason-cell"
                  title={t.exit_reason.map(explain).join(", ")}
                >
                  {t.exit_reason.map(explain).join(", ")}
                </td>
              </tr>
            ))}
        </tbody>
      </table>
    </div>
  );
}
export function Confirm({
  title,
  children,
  onClose,
  onConfirm,
  danger = true,
}: {
  title: string;
  children: ReactNode;
  onClose: () => void;
  onConfirm: () => void;
  danger?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current;
    d?.showModal();
    return () => {
      d?.close();
    };
  }, []);
  return (
    <dialog ref={ref} onCancel={onClose} className="modal">
      <div className="modal-head">
        <ShieldAlert size={23} />
        <h2>{title}</h2>
        <button className="icon-button" aria-label="닫기" onClick={onClose}>
          <X size={18} />
        </button>
      </div>
      <div className="modal-body">{children}</div>
      <div className="modal-actions">
        <button onClick={onClose} autoFocus>
          돌아가기
        </button>
        <button className={danger ? "danger" : "primary"} onClick={onConfirm}>
          확인하고 실행
        </button>
      </div>
    </dialog>
  );
}
