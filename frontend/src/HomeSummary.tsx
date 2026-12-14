import type { State } from "./types";
import { money, number, strategies, clock } from "./api";
import { ko } from "./ko";
import { ArrowUpRight, ShieldCheck, Wallet, Activity } from "lucide-react";

export default function HomeSummary({
  s,
  connected,
  navigate,
}: {
  s: State;
  connected: boolean;
  navigate: (page: string) => void;
}) {
  const waiting = s.orders.filter((o) =>
    [
      "SUBMITTED",
      "PARTIALLY_FILLED",
      "SUBMITTING",
      "CANCEL_PENDING",
      "UNKNOWN",
    ].includes(o.status),
  );
  const ended = s.source === "demo" && s.last_block === "REPLAY_COMPLETE";
  const stale = s.tick_age == null || s.tick_age > s.config.stale_seconds;
  const status =
    !connected || !s.engine_online
      ? [
          "연결 확인이 필요합니다",
          "화면 또는 엔진의 연결이 끊겼습니다. 표시된 값이 최신이 아닐 수 있습니다.",
          "alert",
        ]
      : s.kill_level
        ? [
            "비상정지가 적용되었습니다",
            "신규 주문이 차단되어 있습니다. 보유 수량과 미체결 내역을 확인하세요.",
            "alert",
          ]
        : ended
          ? [
              "샘플 시세 재생이 끝났습니다",
              "기록은 보존됩니다. 백테스트를 실행하거나 설정에서 실제 토스 시세 연결 방법을 확인하세요.",
              "wait",
            ]
          : !s.running
            ? [
                "자동매매가 정지되어 있습니다",
                "아래 ‘모의매매 시작’을 누르면 현재 설정으로 가상 주문 판단을 시작합니다.",
                "wait",
              ]
            : s.paused
              ? [
                  "신규 매수를 잠시 멈췄습니다",
                  "기존 보유분의 매도 판단은 계속됩니다. ‘신규 매수 재개’로 다시 시작할 수 있습니다.",
                  "wait",
                ]
              : !s.market.open
                ? [
                    "거래 시간이 아닙니다",
                    "정규장이 열리고 최신 시세가 준비되면 전략 판단을 재개합니다.",
                    "wait",
                  ]
                : stale || s.ws_status !== "CONNECTED"
                  ? [
                      "최신 시세를 기다리고 있습니다",
                      "시세가 오래되었거나 연결이 끊겨 신규 주문을 보류합니다.",
                      "wait",
                    ]
                  : [
                      "자동매매가 시장을 관찰 중입니다",
                      "전략 조건과 위험 한도를 모두 통과할 때만 가상 주문을 생성합니다.",
                      "active",
                    ];
  const fill = s.fills.at(-1);
  return (
    <section className="home-summary" aria-label="핵심 운영 현황">
      <div className={`home-status ${status[2]}`}>
        <span className="home-kicker">
          <Activity size={17} /> 모의매매 운영 상태
        </span>
        <h2>{status[0]}</h2>
        <p>{status[1]}</p>
        <div className="home-tags">
          <span>{s.source === "demo" ? "샘플 시세" : "토스 실제 시세"}</span>
          <span>아래 수치는 모의매매 전용</span>
        </div>
      </div>
      <div className="home-fact">
        <span className="home-kicker">
          <Wallet size={17} /> 내 보유 현황
        </span>
        <strong>
          {s.position.quantity
            ? `SOXL ${number(s.position.quantity, 0)}주`
            : "보유 종목 없음"}
        </strong>
        <p>
          {s.position.quantity
            ? `평균 매수가 ${money(s.position.average_price)} · 평가손익 ${money(s.account.unrealized, true)}`
            : "매수 조건이 충족될 때까지 현금으로 대기합니다."}
        </p>
        <button onClick={() => navigate("orders")}>
          미체결·확인 중 {waiting.length}건 <ArrowUpRight size={15} />
        </button>
      </div>
      <div className="home-fact">
        <span className="home-kicker">
          <ShieldCheck size={17} /> 오늘의 매매 기준
        </span>
        <strong>{strategies[s.strategy]}</strong>
        <p>
          오늘 진입 {s.daily_entries} / {s.config.max_trades_per_day}회 · 손실
          한도 {number(s.config.max_daily_loss * 100, 1)}%
        </p>
        <p className="home-last-block">
          최근 보류: {s.last_block ? ko(s.last_block) : "없음"}
        </p>
        <small>최근 기록이며 현재 주문 가능 여부와는 다를 수 있습니다.</small>
      </div>
      <div className="home-bottom">
        <p>
          {fill ? (
            <>
              최근 가상 체결 · {clock(fill.time)} 미국 동부 · {ko(fill.side)}{" "}
              {fill.quantity}주 · {money(fill.price)}
            </>
          ) : (
            "아직 체결 내역이 없습니다. 조건이 충족될 때까지 기다립니다."
          )}
        </p>
        <div>
          <button onClick={() => navigate("backtest")}>전략 테스트</button>
          <button onClick={() => navigate("settings")}>
            {s.source === "demo" ? "토스 연결 안내" : "연결·비용 설정"}
          </button>
          <button onClick={() => navigate("logs")}>활동 기록</button>
        </div>
      </div>
    </section>
  );
}
