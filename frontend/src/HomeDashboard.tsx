import { useState } from "react";
import { ArrowUpRight, ChartCandlestick, ShieldCheck, FlaskConical, Clock3 } from "lucide-react";
import type { State } from "./types";
import { money, number, strategies, clock } from "./api";
import { Badge, Card, Empty, Gauge, Panel, TradeTable } from "./components";
import { TradingChart } from "./Charts";
import { explain, ko } from "./ko";

export default function HomeDashboard({s, connected, navigate}: {
  s: State; connected: boolean; navigate: (page: string) => void;
}) {
  const [tf, setTf] = useState(1);
  const online = connected && s.engine_online;
  const stale = s.tick_age == null || s.tick_age > s.config.stale_seconds || s.ws_status !== "CONNECTED";
  const status = !online ? "연결 확인 필요" : s.kill_level ? "비상정지 적용" : !s.running ? "모의매매 정지" : s.paused ? "신규 매수 일시정지" : !s.market.open ? "다음 정규장 대기" : stale ? "최신 시세 수신 대기" : "시장 관찰 중";
  const pending = s.orders.filter(o => !["FILLED", "CANCELLED", "REJECTED"].includes(o.status)).length;
  const marketNames: Record<string,string> = {SOXL: "반도체 지수 · 일일 3배 ETF", QQQ: "나스닥 100 · 시장 흐름 참고", SMH: "반도체 산업 · 시장 흐름 참고"};
  return <div className="home-dashboard">
    <div className="page-title">
      <div><span className="eyebrow">나의 투자 연구실</span><h1>한눈에 보는 투자 현황</h1><p>계좌 상태부터 시장 흐름, 다음 할 일까지 확인하세요.</p></div>
      <button onClick={() => navigate("backtest")} className="primary"><FlaskConical size={16}/>전략 검증하기</button>
    </div>

    <p><a href="/research/briefing.html">Codex 주식 브리핑 · 토스 계좌와 최근 뉴스 확인하기 →</a></p>
    <Panel title="현재 운영 요약" subtitle="모의매매와 실제 계좌를 구분해서 확인하세요." className="operation-overview"
      extra={<span className="tiny"><Clock3 size={13}/> {clock(s.heartbeat)} 미국 동부 기준</span>}>
      <div className="operation-cells">
        <div><span>운영 상태</span><b className={!online || s.kill_level ? "negative" : ""}>{status}</b><small>{s.source === "demo" ? "합성 시세로 기능 확인 중" : "토스 시세 · 가상 자금으로 검증"}</small></div>
        <div><span>실제 주문</span><Badge tone={s.live?.armed ? "red" : "blue"}>{s.live?.armed ? "실거래 켜짐" : "실거래 꺼짐"}</Badge><small>실제 계좌 설정은 별도 관리</small></div>
        <div><span>적용 전략</span><b>{strategies[s.strategy]}</b><small>오늘 진입 {s.daily_entries} / {s.config.max_trades_per_day}회</small></div>
        <div><span>보유 · 대기 주문</span><b>SOXL {number(s.position.quantity,0)}주 · 대기 {pending}건</b><button className="text-button" onClick={() => navigate("orders")}>주문 내역 확인 <ArrowUpRight size={13}/></button></div>
        <div><span>다음 할 일</span><b>{s.market.open ? "조건과 위험 한도 확인" : "과거 전략 비교하기"}</b><small>{s.market.open ? "신호가 있어도 위험 한도 안에서 실행" : "SOXL · TQQQ / 무한매수 · VR"}</small></div>
      </div>
    </Panel>

    <div className="home-account-label"><h2>내 모의 계좌</h2><span>가상 자금 · 미국 달러 · 실제 잔고와 별도</span></div>
    <div className="metrics home-metrics">
      <Card label="총 평가자산" value={money(s.account.equity)} detail="현금 + 보유 주식 평가액"/>
      <Card label="오늘 손익" value={money(s.account.daily_pnl,true)} tone={s.account.daily_pnl > 0 ? "positive" : s.account.daily_pnl < 0 ? "negative" : ""} detail={`${number(s.account.daily_return)}% · 수수료 반영`}/>
      <Card label="주문 가능 금액" value={money(s.account.buying_power)} detail={`보유 주식 ${money(s.account.invested)}`}/>
      <Card label="오늘 매매 수수료" value={money(s.account.today_fees)} detail={`누적 실현 손익 ${money(s.account.realized,true)}`}/>
    </div>

    <Panel title="운용 종목과 시장 흐름" subtitle="SOXL은 모의매매 대상, QQQ·SMH는 판단에 참고하는 지표입니다." className="home-assets">
      <div className="asset-card-grid">{["SOXL","QQQ","SMH"].map(symbol => {
        const q = s.quotes[symbol];
        const change = q?.change_pct;
        return <article className="asset-card" key={symbol}>
          <div className="asset-card-top"><div><h3>{symbol}</h3><p>{marketNames[symbol]}</p></div><Badge tone={symbol === "SOXL" ? "blue" : "muted"}>{symbol === "SOXL" ? "모의 운용" : "시장 지표"}</Badge></div>
          <div className="asset-price"><strong>{money(q?.price)}</strong><span className={change == null || change === 0 ? "muted" : change > 0 ? "positive" : "negative"}>{change == null ? "등락률 확인 중" : `${change > 0 ? "+" : ""}${number(change)}%`}</span></div>
          <div className="asset-facts"><div><span>매수 호가</span><b>{money(q?.bid)}</b></div><div><span>매도 호가</span><b>{money(q?.ask)}</b></div><div><span>최근 갱신</span><b>{q?.time ? clock(q.time) : "대기 중"}</b></div></div>
          <div className="asset-caption">{symbol === "SOXL" ? <><span>현재 판단</span><b>{ko(s.signal?.signal || "WAIT")}</b></> : <><span>용도</span><b>{symbol === "QQQ" ? "미국 성장주 추세 확인" : "반도체 업종 추세 확인"}</b></>}</div>
        </article>;
      })}</div>
    </Panel>

    <div className="home-detail-grid">
      <Panel title="SOXL 가격 흐름" subtitle="완료된 1분봉 기준 · 미국 동부 시간" extra={<div className="segments">{[1,5,15].map(m => <button key={m} className={tf===m ? "active" : ""} onClick={() => setTf(m)}>{m}분</button>)}</div>}>
        {s.bars.length ? <TradingChart state={s} tf={tf}/> : <div className="home-chart-empty"><ChartCandlestick size={36}/><b>완료된 캔들을 기다리고 있어요</b><p>위 종목 카드는 최근 수신한 시세입니다.<br/>차트는 거래 엔진에 1분봉이 쌓이면 표시됩니다.</p></div>}
        <div className="chart-bottom"><span>VWAP · EMA 9 · EMA 20</span><button className="text-button" onClick={() => navigate("trading")}>상세 매매 화면 <ArrowUpRight size={14}/></button></div>
      </Panel>
      <Panel title="오늘의 위험 한도" extra={<ShieldCheck size={18} className="muted"/>}>
        <div className="home-risk">
          <Gauge label="오늘 손실률" value={s.risk.daily_loss_pct} max={s.config.max_daily_loss*100}/>
          <Gauge label="주식 투자 비중" value={s.risk.position_pct} max={s.config.max_position_pct*100}/>
          <div className="home-decision"><span>최근 판단 기록</span><b>{s.last_block ? explain(s.last_block) : explain(s.signal?.reason.at(-1) || "시장 데이터 수신 대기")}</b><small>최근 기록은 현재 상태와 다를 수 있어요.</small></div>
          <button onClick={() => navigate("trading")}>매수·매도 판단 근거 보기 <ArrowUpRight size={14}/></button>
        </div>
      </Panel>
    </div>
    <div className="home-research-link"><div className="home-research-icon"><FlaskConical size={22}/></div><div><h2>전략은 수익과 손실을 함께 비교해요</h2><p>SOXL·TQQQ 비교와 무한매수 V4.0·VR 연구 결과를 확인할 수 있어요.<br/><a href="/research/rebound-lab.html">반등 전략 연구실 · +5% / −3% / 본전 이동 비교</a><br/><a href="/research/readiness.html">자동매매 준비 현황 · 기능 점검과 새 기간 검증</a><br/><a href="/research/sourced-strategies.html">국내·해외 공개 전략 4종 · SOXL·TQQQ 비교</a><br/><a href="/research/cash-first.html">현금 대기·추세 전략 검증 결과 · 9월 22일</a><br/><a href="/research/signal-lab.html">돌파·눌림목 신호 분석실 · 가격 경로와 필터 비교</a></p></div><button onClick={() => navigate("backtest")}>저장된 실험 보기 <ArrowUpRight size={15}/></button></div>
    <Panel title="최근 모의매매 기록" extra={<button className="text-button" onClick={() => navigate("trades")}>전체 보기 <ArrowUpRight size={14}/></button>}>
      {s.trades.length ? <TradeTable trades={s.trades.slice(-5)}/> : <Empty text="아직 완료된 거래가 없습니다. 조건이 충족될 때까지 기다립니다."/>}
    </Panel>
  </div>;
}
