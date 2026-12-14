import { useCallback, useEffect, useState } from "react";
import {
  Activity,
  ArrowUpRight,
  BarChart3,
  ChartCandlestick,
  Check,
  CircleHelp,
  FlaskConical,
  LayoutDashboard,
  ListOrdered,
  Pause,
  Play,
  Settings,
  Shield,
  Square,
  Terminal,
  Workflow,
  X,
  OctagonAlert,
  ChevronRight,
  Radio,
  Wallet,
  Menu,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import type { Metrics, State } from "./types";
import {
  clock,
  get,
  money,
  number,
  post,
  strategies,
  useTerminal,
} from "./api";
import {
  Badge,
  Card,
  Confirm,
  Empty,
  Gauge,
  OrderTable,
  Panel,
  PositionTable,
  TradeTable,
} from "./components";
import { BarChart, EquityChart, TradingChart } from "./Charts";
import Research, { MetricsCards } from "./Research";

import { ko, explain } from "./ko";
import HomeSummary from "./HomeSummary";
import LivePanel from "./LivePanel";
import DecisionPanel from "./DecisionPanel";
import HomeDashboard from "./HomeDashboard";

const nav: { id: string; label: string; icon: LucideIcon }[] = [
  { id: "overview", label: "홈", icon: LayoutDashboard },
  { id: "live", label: "실거래 관리", icon: Shield },
  { id: "trading", label: "매매 화면", icon: ChartCandlestick },
  { id: "strategies", label: "전략 관리", icon: Workflow },
  { id: "backtest", label: "백테스트", icon: FlaskConical },
  { id: "analytics", label: "성과 분석", icon: BarChart3 },
  { id: "orders", label: "주문 내역", icon: ListOrdered },
  { id: "trades", label: "거래 내역", icon: Activity },
  { id: "logs", label: "활동 기록", icon: Terminal },
  { id: "settings", label: "설정", icon: Settings },
];
function StrategyPanel({ s }: { s: State }) {
  const sig = s.signal,
    f = sig?.indicators || {};
  return (
    <Panel
      title="현재 전략 판단"
      extra={<Workflow size={16} className="muted" />}
    >
      <div className="strategy-body">
        <div className="strategy-top">
          <div>
            <span className="eyebrow">현재 신호</span>
            <div
              className={
                "signal " +
                (sig?.signal === "BUY"
                  ? "positive"
                  : sig?.signal === "SELL"
                    ? "negative"
                    : "")
              }
            >
              {ko(sig?.signal || "WAIT")}
            </div>
          </div>
          <div className="score">
            <b>{number(sig?.signal_score, 1)}</b>
            <span>/ 10</span>
            <small>규칙 충족 점수 · 확률 아님</small>
          </div>
        </div>
        <div className="regime">
          <span>시장 흐름</span>
          <Badge tone={f.regime === "BULL_TREND" ? "green" : "muted"}>
            {ko(String(f.regime || "WARMING UP"))}
          </Badge>
        </div>
        <div className="feature-grid">
          {[
            ["VWAP 거리", "vwap_distance", "%"],
            ["QQQ 모멘텀", "qqq_momentum", "%"],
            ["SMH 모멘텀", "smh_momentum", "%"],
            ["거래량 비율", "volume_ratio", "×"],
          ].map(([label, key, unit]) => (
            <div key={key}>
              <span>{label}</span>
              <b>
                {typeof f[key] === "number" ? number(f[key] as number) : "—"}
                {unit}
              </b>
            </div>
          ))}
        </div>
        <div className="why-label">판단 이유</div>
        <details className="strategy-details">
          <summary>
            {explain(sig?.reason.at(-1) || "판단 근거 대기")}
            <span>근거 보기</span>
          </summary>
          <ul className="reason-list">
            {sig?.reason.map((r, i) => (
              <li key={i} className={r.startsWith("✓") ? "confirmed" : ""}>
                {r.startsWith("✓") ? (
                  <Check size={13} />
                ) : (
                  <span className="reason-dot" />
                )}
                <span>{explain(r.replace(/^[✓·] /, ""))}</span>
              </li>
            )) || <li>시장 데이터 수신 대기</li>}
          </ul>
        </details>
        <div className="strategy-name">
          {strategies[s.strategy]}
          <span>1분봉 기준</span>
        </div>
      </div>
    </Panel>
  );
}
function RiskPanel({ s }: { s: State }) {
  const c = s.config;
  return (
    <Panel
      title="위험관리 현황"
      extra={
        <Badge tone={s.kill_level ? "red" : "green"}>
          {ko(s.kill_level ? "비상정지" : "ARMED")}
        </Badge>
      }
    >
      <div className="risk-body">
        <Gauge
          label="오늘 손실률"
          value={s.risk.daily_loss_pct}
          max={c.max_daily_loss * 100}
        />
        <Gauge
          label="투자 비중"
          value={s.risk.position_pct}
          max={c.max_position_pct * 100}
        />
        <Gauge
          label="손절 기준 예상 위험"
          value={s.risk.trade_risk_pct}
          max={c.max_risk_per_trade * 100}
        />
        <div className="risk-counters">
          <span>
            오늘 진입 횟수
            <b>
              {s.daily_entries} <i>/ {c.max_trades_per_day}</i>
            </b>
          </span>
          <span>
            연속 손실 횟수
            <b>
              {s.consecutive_losses} <i>/ {c.max_consecutive_losses}</i>
            </b>
          </span>
        </div>
        {s.last_block && (
          <div className="block-reason">
            <Shield size={13} />
            <span>
              최근 주문 보류 이유 <b>{ko(s.last_block)}</b>
            </span>
          </div>
        )}
        <p className="tiny muted">
          위험 예산은 손실 상한 보장이 아닙니다. 갭·체결 지연으로 초과할 수
          있습니다.
        </p>
      </div>
    </Panel>
  );
}
function Overview({
  s,
  connected,
  navigate,
  trading = false,
}: {
  s: State;
  connected: boolean;
  navigate: (page: string) => void;
  trading?: boolean;
}) {
  const [tf, setTf] = useState(1),
    [tab, setTab] = useState("positions");
  const a = s.account,
    q = s.quotes.SOXL;
  return (
    <>
      <div className="page-title">
        <div>
          <div className="eyebrow">내 모의매매 현황</div>
          <h1>
            {trading ? "매매 화면" : "한눈에 보는 내 계좌"}
            <span className="title-dot" />
          </h1>
          <p>
            {s.source === "demo"
              ? "합성 시세 리플레이 · 실행 경로 검증 중"
              : "실제 Toss 시세 · 가상 자금으로 전략 검증"}
          </p>
        </div>
        <div className="session-time">
          <span>
            {s.market_time
              ? new Date(s.market_time).toLocaleDateString("ko-KR", {
                  timeZone: "America/New_York",
                  month: "short",
                  day: "numeric",
                  year: "numeric",
                })
              : "—"}
          </span>
          <b>
            {s.market_time ? clock(s.market_time) : "—"}{" "}
            <small>미국 동부</small>
          </b>
        </div>
      </div>
      <div className="metrics">
        <Card
          label="총 평가자산"
          value={money(a.equity)}
          detail={
            <>
              <span className="mini-dot" /> 가상 계좌 · 미국 달러
            </>
          }
        >
          <Wallet className="card-icon" size={17} />
        </Card>
        <Card
          label="오늘 손익"
          value={money(a.daily_pnl, true)}
          tone={a.daily_pnl >= 0 ? "positive" : "negative"}
          detail={
            <span className={a.daily_pnl >= 0 ? "positive" : "negative"}>
              {a.daily_return >= 0 ? "↗ +" : "↘ "}
              {number(a.daily_return)}%{" "}
              <span className="muted">오늘 수익률</span>
            </span>
          }
        />
        <Card
          label="주문 가능 금액"
          value={money(a.buying_power)}
          detail={`현금 ${money(a.cash)}`}
        />
        <Card
          label="보유 수량"
          value={
            <>
              {number(s.position.quantity, 0)} <small>SOXL</small>
            </>
          }
          detail={
            s.position.quantity
              ? `평균 ${money(s.position.average_price)} · 평가손익 ${money(a.unrealized, true)}`
              : "현재 보유 종목 없음"
          }
        />
        <Card
          label="오늘 손실 한도 사용"
          value={
            <>
              {number(s.risk.daily_loss_pct)}
              <small> / {number(s.config.max_daily_loss * 100, 1)}%</small>
            </>
          }
          detail={`오늘 수수료 ${money(a.today_fees)}`}
        >
          <div className="mini-progress">
            <i
              style={{
                width: `${Math.min(100, (s.risk.daily_loss_pct / (s.config.max_daily_loss * 100)) * 100)}%`,
              }}
            />
          </div>
        </Card>
      </div>
      {!trading && (
        <HomeSummary s={s} connected={connected} navigate={navigate} />
      )}
      <DecisionPanel s={s} />
      <div className="terminal-grid">
        <div className="main-column">
          <Panel
            className="price-panel"
            title="SOXL"
            subtitle="미국 반도체 지수 3배 ETF · 모의매매 대상"
            extra={
              <div className="chart-price">
                <b>{money(q?.price)}</b>
                <span
                  className={
                    (q?.change_pct || 0) >= 0 ? "positive" : "negative"
                  }
                >
                  {q?.change_pct == null
                    ? "등락률 확인 중"
                    : `${q.change_pct >= 0 ? "+" : ""}${number(q.change_pct)}%`}
                </span>
              </div>
            }
          >
            <div className="chart-toolbar">
              <div className="segments">
                {[1, 5, 15].map((m) => (
                  <button
                    key={m}
                    className={tf === m ? "active" : ""}
                    onClick={() => setTf(m)}
                  >
                    {m}분
                  </button>
                ))}
              </div>
              <div className="chart-legend">
                <span>
                  <i style={{ background: "#e4bd6b" }} />
                  VWAP
                </span>
                <span>
                  <i style={{ background: "#75aaf0" }} />
                  EMA 9
                </span>
                <span>
                  <i style={{ background: "#ac8bdb" }} />
                  EMA 20
                </span>
                <span className="muted">거래량</span>
              </div>
              <span className="tiny muted">
                {s.source === "demo" ? "합성 데이터" : "토스 · 완료된 캔들"}
              </span>
            </div>
            {s.bars.length ? (
              <TradingChart state={s} tf={tf} />
            ) : (
              <Empty text="완료된 1분봉을 기다리고 있습니다." />
            )}
            <div className="chart-bottom">
              <span>
                <Radio size={12} />{" "}
                {s.source === "demo"
                  ? "샘플 시세 · 1초마다 1분봉 재생"
                  : "토스 공식 캔들 · 실시간 시세"}
              </span>
              <span>스크롤로 확대 · 미국 동부 시간</span>
            </div>
          </Panel>
          <Panel
            title="관심 종목 시세"
            subtitle="반도체와 미국 시장 흐름을 함께 확인하세요"
            extra={<span className="tiny muted">6개 종목</span>}
          >
            <div className="market-grid">
              {["SOXL", "QQQ", "SMH", "NVDA", "AMD", "AVGO"].map((sym) => {
                const quote = s.quotes[sym];
                return (
                  <div
                    className={
                      "market-tile " + (sym === "SOXL" ? "highlight" : "")
                    }
                    key={sym}
                  >
                    <div>
                      <b>{sym}</b>
                      <span className="tiny muted">
                        {sym === "SOXL"
                          ? "3× ETF"
                          : sym === "QQQ" || sym === "SMH"
                            ? "ETF"
                            : "NASDAQ"}
                      </span>
                    </div>
                    <strong>{money(quote?.price)}</strong>
                    <span
                      className={
                        (quote?.change_pct || 0) >= 0 ? "positive" : "negative"
                      }
                    >
                      {quote?.change_pct == null
                        ? "—"
                        : `${quote.change_pct >= 0 ? "+" : ""}${number(quote.change_pct)}%`}
                    </span>
                    <div className="market-spread">
                      <span>매수 {number(quote?.bid)}</span>
                      <span>매도 {number(quote?.ask)}</span>
                    </div>
                    <span className="tiny muted">
                      {quote?.spread_estimated
                        ? "추정 호가"
                        : "매수 / 매도 호가"}{" "}
                      · 거래량 {number(quote?.volume, 0)}
                    </span>
                  </div>
                );
              })}
            </div>
          </Panel>
        </div>
        <aside className="context-column">
          <StrategyPanel s={s} />
          <RiskPanel s={s} />
        </aside>
      </div>
      <Panel
        title="보유·주문·거래 내역"
        extra={
          <div className="segments">
            {[
              ["positions", "보유 종목", s.position.quantity ? 1 : 0],
              ["orders", "주문 내역", s.orders.length],
              ["trades", "거래 내역", s.trades.length],
            ].map(([k, v, n]) => (
              <button
                key={k}
                className={tab === k ? "active" : ""}
                onClick={() => setTab(String(k))}
              >
                {v} <span>{n}</span>
              </button>
            ))}
          </div>
        }
      >
        {tab === "positions" ? (
          <PositionTable s={s} />
        ) : tab === "orders" ? (
          <OrderTable orders={s.orders.slice(-15)} />
        ) : (
          <TradeTable trades={s.trades.slice(-15)} />
        )}
      </Panel>
    </>
  );
}
function Analytics({ s }: { s: State }) {
  const [m, setM] = useState<Metrics | null>(null);
  useEffect(() => {
    get<Metrics>("analytics")
      .then(setM)
      .catch(() => {});
  }, [s.trades.length]);
  return (
    <div className="page-stack">
      <div className="page-title">
        <div>
          <span className="eyebrow">비용을 반영한 성과</span>
          <h1>성과 분석</h1>
          <p>전체 세션 · 실제 체결 비용을 가정한 모의매매 성과</p>
        </div>
        <Badge tone="amber">
          {s.source === "demo" ? "합성 데이터" : "모의매매"}
        </Badge>
      </div>
      {m && (
        <>
          <div className="notice">
            <CircleHelp size={16} />
            <b>{explain(m.edge_conclusion)}</b>
          </div>
          <MetricsCards m={m} />
          <div className="research-grid">
            <Panel title="총 평가자산 추이">
              <EquityChart curve={s.equity_curve} />
            </Panel>
            <Panel title="일별 손익">
              <BarChart
                data={m.daily_pnl.map((x) => ({
                  label: x.date.slice(5),
                  value: x.pnl,
                }))}
              />
            </Panel>
          </div>
          <div className="research-grid">
            <Panel title="거래별 손익">
              <BarChart
                data={s.trades
                  .slice(-60)
                  .map((x, i) => ({ label: String(i + 1), value: x.net_pnl }))}
              />
            </Panel>
            <Panel title="손익과 비용 상세">
              <div className="facts">
                <div>
                  <span>비용 차감 전 확정 손익</span>
                  <b>{money(m.gross_pnl, true)}</b>
                </div>
                <div>
                  <span>청산 거래 수수료</span>
                  <b>{money(m.fees)}</b>
                </div>
                <div>
                  <span>체결 가격 차이 비용 · 체결가에 포함</span>
                  <b>{money(m.slippage_cost)}</b>
                </div>
                <div>
                  <span>비용 차감 후 확정 손익</span>
                  <b>{money(m.realized_pnl, true)}</b>
                </div>
                <div>
                  <span>평가손익</span>
                  <b>{money(s.account.unrealized, true)}</b>
                </div>
              </div>
            </Panel>
          </div>
        </>
      )}
    </div>
  );
}
function SettingsPage({ s }: { s: State }) {
  return (
    <div className="page-stack">
      <div className="page-title">
        <div>
          <span className="eyebrow">운영 설정</span>
          <h1>설정</h1>
          <p>
            설정 변경은 프로젝트의 .env 파일에서 적용한 후 엔진을 재시작하세요.
          </p>
        </div>
        <Badge tone={s.live?.armed ? "red" : "amber"}>
          {s.live?.armed ? "실거래 실행 중" : "실거래 꺼짐"}
        </Badge>
      </div>
      <div className="research-grid">
        <Panel title="실행 환경">
          <div className="facts">
            <div>
              <span>주문 방식</span>
              <b>모의매매 / 별도 실거래 관리</b>
            </div>
            <div>
              <span>시세 출처</span>
              <b>{s.source === "demo" ? "합성 시세 재생" : "토스 공식 API"}</b>
            </div>
            <div>
              <span>실제 주문</span>
              <b className="negative">
                {s.live?.armed
                  ? "실행 중 · 실거래 관리 확인"
                  : "실거래 관리에서 설정 후 시작"}
              </b>
            </div>
            <div>
              <span>비상정지 3단계 청산</span>
              <b>
                {s.config.allow_kill_liquidation ? "사용 허용됨" : "사용 안 함"}
              </b>
            </div>
            <div>
              <span>접속 범위</span>
              <b>이 컴퓨터에서만 접속</b>
            </div>
            <div>
              <span>API 인증 정보</span>
              <b>이 컴퓨터의 설정 파일에만 보관</b>
            </div>
          </div>
        </Panel>
        <Panel title="거래비용 가정 · 연구용">
          <div className="facts">
            <div>
              <span>매수 / 매도 수수료</span>
              <b>
                {number(s.config.buy_commission * 100, 3)}% /{" "}
                {number(s.config.sell_commission * 100, 3)}%
              </b>
            </div>
            <div>
              <span>미국 SEC 매도 제비용</span>
              <b>{number(s.config.sec_fee * 100, 5)}%</b>
            </div>
            <div>
              <span>편도 체결 가격 차이</span>
              <b>{s.config.slippage_bps} bp</b>
            </div>
            <div>
              <span>추정 매수·매도 호가 차이</span>
              <b>{s.config.spread_bps} bp</b>
            </div>
            <div>
              <span>오래된 시세 차단 기준</span>
              <b>{s.config.stale_seconds}초</b>
            </div>
          </div>
        </Panel>
      </div>
      <Panel
        title="토스 API 연결 안내"
        subtitle="키 연결만으로 실거래가 시작되지는 않습니다. 실거래 관리에서 별도로 시작합니다."
      >
        <ol className="setup-steps">
          <li>
            <b>Open API 전용 키 준비</b>
            <span>
              토스 WTS 설정에서 client_id와 client_secret을 발급하세요. 토스
              로그인 비밀번호는 사용하지 않습니다.
            </span>
          </li>
          <li>
            <b>허용 IP 등록과 로컬 설정</b>
            <span>
              API 허용 IP를 등록한 후 자동매매 프로세스를 종료하고, 이 컴퓨터의
              .env에 키와 실제 시세용 별도 DB를 설정합니다. 계좌 조회에는
              accountSeq도 필요합니다.
            </span>
          </li>
          <li>
            <b>재시작 후 연결 확인</b>
            <span>
              토스 연결 상태와 최신 시세를 확인하세요. 실제 계좌 잔액과 이
              화면의 가상 자금은 별도로 관리됩니다.
            </span>
          </li>
        </ol>
      </Panel>
      <Panel
        title="토스 실제 계좌 · 조회 전용"
        subtitle="실제 계좌는 모의매매 자금과 합산하지 않습니다."
      >
        {s.broker_account?.holdings ? (
          <>
            <div className="notice inline">
              실제 주문 가능 금액 ·{" "}
              {money(
                Number(s.broker_account.buying_power?.cashBuyingPower || 0),
              )}{" "}
              · {s.broker_account.updated}
            </div>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>종목</th>
                    <th>종목명</th>
                    <th>수량</th>
                    <th>평균 매수가</th>
                    <th>현재가</th>
                  </tr>
                </thead>
                <tbody>
                  {s.broker_account.holdings.items.map((p) => (
                    <tr key={p.symbol}>
                      <td>{p.symbol}</td>
                      <td>{p.name}</td>
                      <td>{p.quantity}</td>
                      <td>{p.averagePurchasePrice}</td>
                      <td>{p.lastPrice}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <Empty text="실제 계좌 조회 정보가 아직 없습니다. 위의 연결 안내를 확인하세요. 실제 계좌번호·토큰은 화면에 표시하지 않습니다." />
        )}
      </Panel>
    </div>
  );
}
export default function App() {
  const { state: s, connected } = useTerminal(),
    [page, setPage] = useState("overview"),
    [toast, setToast] = useState(""),
    [modal, setModal] = useState<string | null>(null),
    [level, setLevel] = useState(2),
    [filter, setFilter] = useState("ALL"),
    [navOpen, setNavOpen] = useState(false);
  const notify = useCallback((text: string) => setToast(text), []);
  useEffect(() => {
    window.scrollTo({ top: 0, behavior: "instant" });
  }, [page]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(""), 6500);
    return () => clearTimeout(t);
  }, [toast]);
  const [lastFill, setLastFill] = useState("");
  useEffect(() => {
    const f = s?.fills.at(-1);
    if (f && lastFill && f.id !== lastFill)
      notify(
        `${ko(f.side)} ${f.quantity} SOXL · ${money(f.price)} · 모의 체결`,
      );
    if (f) setLastFill(f.id);
  }, [s?.fills, lastFill, notify]);
  async function control(action: string, extra: Record<string, unknown> = {}) {
    try {
      const result = await post<{ id: string }>("control", {
        id: crypto.randomUUID(),
        action,
        ...extra,
      });
      for (let i = 0; i < 20; i++) {
        await new Promise((r) => setTimeout(r, 250));
        const status = await get<{ status: string; result: string }>(
          "control/" + result.id,
        );
        if (status.status === "APPLIED") {
          notify("적용 완료 · " + ko(action));
          return;
        }
        if (status.status === "FAILED") throw Error(status.result);
      }
      notify("명령 처리 지연 · 로그를 확인하세요");
    } catch (e) {
      notify(explain(String(e).replace(/^Error: /, "")));
    }
  }
  const ready = s?.ready && s.account;
  return (
    <div className="app-shell">
      <aside className={"sidebar " + (navOpen ? "expanded" : "")}>
        <a
          href="#"
          className="brand"
          onClick={(e) => {
            e.preventDefault();
            setPage("overview");
          }}
        >
          <span className="brand-icon">
            <ChartCandlestick size={23} />
          </span>
          <div>
            <b>
              SOXL<span> / </span>
            </b>
            <small>모의매매 연구실</small>
          </div>
        </a>
        <div className="workspace">
          <span className="workspace-avatar">P</span>
          <div>
            <b>나의 투자 연구실</b>
            <small>가상 계좌</small>
          </div>
          <ChevronRight size={14} />
        </div>
        <div className="nav-label">메뉴</div>
        <nav>
          {nav.map(({ id, label, icon: Icon }) => (
            <button
              key={id}
              aria-label={label}
              className={page === id ? "selected" : ""}
              onClick={() => {
                setPage(id);
                setNavOpen(false);
              }}
            >
              <Icon size={18} />
              <span>{label}</span>
              {id === "backtest" && <small>연구</small>}
            </button>
          ))}
          <button onClick={() => { window.location.href = "/research/briefing.html"; }}>
            <FlaskConical size={18} /><span>Codex 주식 브리핑</span><small>조회</small>
          </button>
          <button onClick={() => { window.location.href = "/research/rebound-lab.html"; }}>
            <FlaskConical size={18} /><span>반등 전략 연구실</span><small>신규</small>
          </button>
        </nav>
        <div className="sidebar-bottom">
          <div className="research-note">
            <Shield size={18} />
            <b>손실 관리부터 차근차근</b>
            <p>
              검증되지 않은 수익을
              <br />
              가정하지 않습니다.
            </p>
          </div>
          <div className="version">
            <span className="mini-dot" /> 내 컴퓨터에서 실행 중{" "}
            <span>v0.1</span>
          </div>
        </div>
      </aside>
      <div className="workspace-main">
        <header className="topbar">
          <button
            className="icon-button mobile-menu"
            aria-label="메뉴"
            onClick={() => setNavOpen(!navOpen)}
          >
            <Menu size={20} />
          </button>
          <div className="breadcrumb">
            내 계좌 <ChevronRight size={13} />
            <b>{nav.find((n) => n.id === page)?.label}</b>
          </div>
          <div className="header-status">
            <Badge tone={s?.live?.armed ? "red" : "amber"}>
              {s?.live?.armed ? "실거래 실행 중" : "실거래 꺼짐"}
            </Badge>
            <span className="status-text hide-small">
              {s?.source === "demo" ? "가상 시장" : "미국 시장"}{" "}
              <b>{s?.market?.open ? "거래 시간" : "장 마감"}</b>
            </span>
            <span className="status-text">
              <i
                className={
                  connected && s?.engine_online && s.running
                    ? "green-dot"
                    : "red-dot"
                }
              />
              모의매매{" "}
              <b>
                {!s?.engine_online
                  ? "응답 없음"
                  : s.kill_level
                    ? "비상정지"
                    : s.running
                      ? "실행 중"
                      : "정지"}
              </b>
            </span>
            <span className="status-text hide-medium">
              토스 <b>{s?.toss_status === "CONNECTED" ? "연결됨" : "미연결"}</b>
            </span>
            <span className="status-text hide-small">
              시세 연결{" "}
              <b>
                {connected && s?.ws_status === "CONNECTED"
                  ? "연결됨"
                  : "연결 끊김"}
              </b>
            </span>
            <div className="header-divider" />
            <span className="last-tick hide-small">
              시세 갱신{" "}
              <b>{s?.tick_age == null ? "—" : `${number(s.tick_age, 1)}초`}</b>
            </span>
          </div>
        </header>
        <main>
          {ready &&
            (page === "overview" ||
              s.live?.armed ||
              !!s.live?.quantity ||
              !!s.live?.orders.some(
                (o) => !["FILLED", "CANCELLED", "REJECTED"].includes(o.status),
              )) && (
              <div
                className={
                  s.live?.armed || s.live?.quantity
                    ? "live-banner active"
                    : "live-banner"
                }
              >
                <div>
                  <b>
                    {s.live?.armed
                      ? "실제 계좌 자동매매 실행 중"
                      : "실제 계좌 자동매매 꺼짐"}
                  </b>
                  <span>
                    달러 주문 가능 {money(s.live?.available_usd)} · 실제 SOXL{" "}
                    {number(s.live?.actual_quantity, 0)}주 · 모의매매와 별도
                    관리
                  </span>
                </div>
                <button onClick={() => setPage("live")}>
                  실거래 관리 열기 <ArrowUpRight size={15} />
                </button>
              </div>
            )}
          {!connected && (
            <div className="connection-banner">
              <OctagonAlert size={16} />
              화면 연결 끊김 · 재연결 중 · 표시된 값은 최신 상태가 아닐 수
              있습니다.
            </div>
          )}
          {ready && s.source === "demo" && (
            <div className="source-banner">
              <span>
                <FlaskConical size={14} />
                <b>샘플 데이터</b> 실제 돈이 아닌 가상 자금으로 연습 중
              </span>
              <span>가상 자금 · 실제 주문 없음</span>
            </div>
          )}
          {ready && !s.engine_online && (
            <div className="connection-banner">
              <OctagonAlert size={16} />
              엔진 응답 없음 · 거래 엔진을 재시작하세요.
            </div>
          )}
          {ready && s.kill_level > 0 && (
            <div className="connection-banner">
              비상정지 · 단계 {s.kill_level} · 신규 주문 차단됨{" "}
              <button onClick={() => setModal("reset_kill")}>
                정지 해제 검토
              </button>
            </div>
          )}
          {!ready ? (
            <div className="loading-state">
              <ChartCandlestick size={38} />
              <h1>터미널 연결 대기</h1>
              <p>API와 거래 엔진을 시작하면 계좌와 차트가 표시됩니다.</p>
              <span className="skeleton" />
            </div>
          ) : (
            <>
              {page === "live" && <LivePanel s={s} connected={connected} />}
              {page === "overview" && <HomeDashboard s={s} connected={connected} navigate={setPage} />}
              {page === "trading" && (
                <Overview
                  s={s}
                  connected={connected}
                  navigate={setPage}
                  trading
                />
              )}
              {page === "strategies" && (
                <div className="page-stack">
                  <div className="page-title">
                    <div>
                      <span className="eyebrow">전략 선택</span>
                      <h1>전략 관리</h1>
                      <p>
                        전략은 독립적으로 평가합니다. 한 번에 하나의 전략만
                        주문을 생성합니다.
                      </p>
                    </div>
                  </div>
                  <div className="strategy-cards">
                    {Object.entries(strategies).map(([key, label]) => {
                      const ts = s.trades.filter((t) => t.strategy === key),
                        net = ts.reduce((a, t) => a + t.net_pnl, 0);
                      return (
                        <Panel
                          key={key}
                          title={label}
                          extra={
                            <Badge
                              tone={s.strategy === key ? "green" : "muted"}
                            >
                              {s.strategy === key ? "사용 중" : "연구 후보"}
                            </Badge>
                          }
                        >
                          <div className="strategy-card-body">
                            <div className="strategy-stats">
                              <span>
                                청산 거래<b>{ts.length}</b>
                              </span>
                              <span>
                                순손익
                                <b
                                  className={net >= 0 ? "positive" : "negative"}
                                >
                                  {money(net, true)}
                                </b>
                              </span>
                              <span>
                                판단 주기<b>1분봉</b>
                              </span>
                            </div>
                            <div className="button-row">
                              <button
                                disabled={s.strategy === key || !connected}
                                onClick={() =>
                                  void control("strategy", { strategy: key })
                                }
                              >
                                이 전략 선택 <ArrowUpRight size={14} />
                              </button>
                              <button
                                onClick={() =>
                                  void control("toggle_strategy", {
                                    strategy: key,
                                  })
                                }
                              >
                                {s.enabled_strategies.includes(key)
                                  ? "사용 중 ✓"
                                  : "사용 안 함"}
                              </button>
                            </div>
                          </div>
                        </Panel>
                      );
                    })}
                  </div>
                </div>
              )}
              {page === "backtest" && <Research notify={notify} />}
              {page === "analytics" && <Analytics s={s} />}
              {page === "orders" && (
                <div className="page-stack">
                  <div className="page-title">
                    <h1>주문 내역</h1>
                    <Badge tone="amber">모의매매 전용</Badge>
                  </div>
                  <Panel
                    title="주문 처리 내역"
                    subtitle="주문 상태가 불명확하면 자동으로 다시 주문하지 않습니다."
                  >
                    <OrderTable orders={s.orders} />
                  </Panel>
                </div>
              )}
              {page === "trades" && (
                <div className="page-stack">
                  <div className="page-title">
                    <h1>거래 내역</h1>
                  </div>
                  <Panel
                    title="확정된 거래 성과"
                    subtitle="모의 체결된 수량 기준 · 비용 차감 후 손익"
                  >
                    <TradeTable trades={s.trades} />
                  </Panel>
                </div>
              )}
              {page === "logs" && (
                <div className="page-stack">
                  <div className="page-title">
                    <h1>활동 기록</h1>
                    <select
                      aria-label="로그 필터"
                      value={filter}
                      onChange={(e) => setFilter(e.target.value)}
                    >
                      {[
                        "ALL",
                        "ERROR",
                        "WARNING",
                        "RISK",
                        "TRADE",
                        "ORDER",
                        "SYSTEM",
                      ].map((x) => (
                        <option key={x} value={x}>
                          {ko(x)}
                        </option>
                      ))}
                    </select>
                  </div>
                  <Panel
                    title="최근 활동"
                    subtitle="새로운 이벤트가 위에 표시됩니다."
                  >
                    <div className="log-list">
                      {s.logs
                        .filter(
                          (l) => filter === "ALL" || l.category === filter,
                        )
                        .reverse()
                        .map((l, i) => (
                          <div className="log-line" key={i}>
                            <time>{clock(l.time)}</time>
                            <Badge
                              tone={
                                ["ERROR", "RISK"].includes(l.category)
                                  ? "red"
                                  : l.category === "TRADE"
                                    ? "green"
                                    : "muted"
                              }
                            >
                              {ko(l.category)}
                            </Badge>
                            <span>{explain(l.message)}</span>
                          </div>
                        ))}
                    </div>
                  </Panel>
                </div>
              )}
              {page === "settings" && <SettingsPage s={s} />}
            </>
          )}
        </main>
        <footer className="control-dock">
          <div className="dock-status">
            <Shield size={17} />
            <span>
              <b>{s?.kill_level ? "비상정지 적용 중" : "위험관리 작동 중"}</b>
              <small>
                {s?.source === "demo" ? "샘플 시세" : "정규장만 거래"} ·
                모의매매
              </small>
            </span>
          </div>
          <div className="dock-buttons">
            <button
              disabled={!ready || !connected}
              onClick={() =>
                s?.running ? setModal("stop") : void control("start")
              }
            >
              {s?.running ? <Square size={14} /> : <Play size={14} />}{" "}
              {s?.running ? "전체 자동매매 정지" : "모의매매 시작"}
            </button>
            <button
              disabled={!ready || !connected || !!s?.kill_level}
              onClick={() => void control(s?.paused ? "resume" : "pause")}
            >
              {s?.paused ? <Play size={14} /> : <Pause size={14} />}{" "}
              {s?.paused ? "모의 매수 재개" : "모의 매수 일시정지"}
            </button>
            <button
              className="hide-small"
              disabled={!ready || !connected}
              onClick={() => setModal("cancel")}
            >
              모의 미체결 취소
            </button>
            <button
              className="danger emergency"
              disabled={!ready || !connected}
              onClick={() => setModal("kill")}
            >
              <OctagonAlert size={16} /> 비상정지
            </button>
          </div>
        </footer>
      </div>
      {toast && (
        <div className="toast" role="status">
          <InfoIcon />
          <span>{toast}</span>
          <button aria-label="알림 닫기" onClick={() => setToast("")}>
            <X size={15} />
          </button>
        </div>
      )}
      {modal && (
        <Confirm
          title={
            modal === "kill"
              ? "비상정지"
              : modal === "reset_kill"
                ? "킬 스위치 해제"
                : modal === "stop"
                  ? "엔진 정지"
                  : "미체결 주문 취소"
          }
          onClose={() => setModal(null)}
          onConfirm={() => {
            void control(modal, { confirmation: "CONFIRM", level });
            setModal(null);
          }}
        >
          {modal === "kill" ? (
            <>
              <p>
                모의매매와 실거래를 정지합니다. 실거래 미체결은 취소 요청하며
                보유 주식은 유지됩니다.
              </p>
              <label className="modal-label">
                정지 정책
                <select
                  value={level}
                  onChange={(e) => setLevel(+e.target.value)}
                >
                  <option value={1}>1단계 · 신규 주문 차단</option>
                  <option value={2}>
                    2단계 · 신규 주문 차단 + 미체결 취소
                  </option>
                  <option
                    value={3}
                    disabled={!s?.config.allow_kill_liquidation}
                  >
                    3단계 · 모의 포지션 청산 (실제 주식 유지)
                  </option>
                </select>
              </label>
              <div className="notice inline">
                단계 선택은 모의매매에 적용됩니다. 모든 단계에서 실거래 자동
                손절도 멈춥니다. 실제 계좌는 토스 앱에서 확인하세요.
              </div>
            </>
          ) : (
            <p>
              {modal === "reset_kill"
                ? "킬 스위치를 해제해도 신규 진입은 일시정지 상태를 유지합니다. 확인 후 ‘신규 매수 재개’를 누르세요."
                : modal === "stop"
                  ? "모의매매와 실거래의 주문 생성을 정지하고 미체결 취소를 요청합니다. 실제 보유 주식은 유지되며 자동 손절도 멈춥니다."
                  : "모의매매 미체결 주문의 남은 수량을 모두 취소합니다. 이미 체결된 수량은 유지됩니다."}
            </p>
          )}
        </Confirm>
      )}
    </div>
  );
}
function InfoIcon() {
  return <Activity size={17} />;
}
