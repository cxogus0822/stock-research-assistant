/** Display labels only: API identifiers and persisted records remain unchanged. */
const labels: Record<string, string> = {
  PAPER_START_REQUIRED: "모의매매 시작과 매수 재개를 기다립니다",
  INVALID_OR_STALE_ORDERBOOK: "호가가 잘못되었거나 오래되어 새 호가를 기다립니다",
  ENTRY_HISTORY_UNAVAILABLE: "매수 판단에 필요한 분봉 상태를 확인하고 있습니다",
  ENTRY_HISTORY_WARMUP: "개장 후 매수 판단에 필요한 분봉을 모으고 있습니다",
  ENTRY_HISTORY_STALE: "매수 판단에 필요한 최신 완료 분봉을 기다립니다",
  ENTRY_HISTORY_INVALID: "순서나 형식이 잘못된 분봉이 있어 매수를 보류합니다",
  ENTRY_HISTORY_INCOMPLETE: "당일 분봉이 빠져 있어 신규 매수를 보류합니다",
  HISTORY_REPAIR_WAIT_NEW_BAR: "빠진 분봉을 복구했고 다음 완료 분봉부터 매수를 판단합니다",
  HISTORY_REVISION_CONFLICT: "기존에 저장한 시세와 달라 분봉 복구를 보류합니다",
  CANDLE_DUPLICATE_CONFLICT: "같은 시각의 분봉 값이 서로 달라 조회를 중단했습니다",
  CANDLE_RESPONSE_INVALID: "분봉 조회 응답이 올바르지 않습니다",
  CANDLE_REQUEST_INVALID: "분봉 조회 조건을 확인해야 합니다",
  CANDLE_RANGE_INVALID: "분봉 조회 범위를 확인해야 합니다",
  CANDLE_RECEIPT_INVALID: "분봉 수신 시각을 확인할 수 없습니다",
  BUY: "매수",
  SELL: "매도",
  WAIT: "관망",
  HOLD: "보유",
  BULL_TREND: "상승 추세",
  BEAR_TREND: "하락 추세",
  SIDEWAYS: "횡보",
  HIGH_VOLATILITY: "변동성 높음",
  LOW_VOLATILITY: "변동성 낮음",
  RISK_OFF: "위험 회피",
  "WARMING UP": "지표 준비 중",
  CONNECTED: "연결됨",
  DISCONNECTED: "연결 끊김",
  NOT_CONFIGURED: "설정 필요",
  RECONNECTING: "재연결 중",
  RUNNING: "실행 중",
  STOPPED: "정지",
  OFFLINE: "응답 없음",
  HALTED: "비상정지",
  ARMED: "보호 중",
  OPEN: "거래 시간",
  CLOSED: "장 마감",
  ACTIVE: "사용 중",
  RESEARCH: "연구 후보",
  MARKET: "시장가",
  LIMIT: "지정가",
  PAPER: "모의매매",
  "DRY RUN": "모의매매",
  CREATED: "생성",
  SUBMITTING: "제출 중",
  SUBMITTED: "접수",
  PARTIALLY_FILLED: "일부 체결",
  FILLED: "체결 완료",
  CANCEL_PENDING: "취소 중",
  CANCELLED: "취소됨",
  REJECTED: "거절됨",
  UNKNOWN: "상태 확인 필요",
  EXPIRED: "만료됨",
  COMPLETED: "완료",
  FAILED: "실패",
  INTERRUPTED: "중단됨",
  PENDING: "대기",
  APPLIED: "반영됨",
  ALL: "전체",
  ERROR: "오류",
  WARNING: "주의",
  RISK: "위험관리",
  TRADE: "체결",
  ORDER: "주문",
  SYSTEM: "시스템",
  SYNTHETIC: "합성 데이터",
  IMPORTED: "가져온 데이터",
  USER_IMPORTED: "가져온 데이터",
  TOSS: "토스 시세",
  KILL_SWITCH: "비상정지로 신규 주문이 차단되었습니다",
  ENTRIES_PAUSED: "신규 매수를 일시정지했습니다",
  WEBSOCKET_DISCONNECTED: "시세 연결이 끊겨 주문을 보류합니다",
  STALE_MARKET_DATA: "최신 시세를 기다리고 있습니다",
  INVALID_PRICE: "유효하지 않은 가격을 수신했습니다",
  PENDING_OR_UNKNOWN_ORDER: "기존 주문의 체결·취소 결과를 확인 중입니다",
  MARKET_CLOSED: "정규 거래 시간이 아닙니다",
  CLOSE_ENTRY_CUTOFF: "장 마감이 가까워 신규 매수를 중단했습니다",
  MAX_DAILY_LOSS: "오늘의 손실 한도에 도달했습니다",
  MAX_TRADES_PER_DAY: "오늘의 최대 진입 횟수에 도달했습니다",
  MAX_CONSECUTIVE_LOSSES: "연속 손실 한도에 도달했습니다",
  MAX_POSITION_SIZE: "최대 투자 비중에 도달했습니다",
  MAX_TRADE_RISK: "한 거래의 허용 위험을 초과합니다",
  INVALID_BAR: "잘못된 캔들 데이터를 제외했습니다",
  PRICE_JUMP_QUARANTINED: "비정상적인 가격 급변을 확인 중입니다",
  PRICE_JUMP_RECOVERED: "새 분봉·호가·체결 확인 후 급변 격리를 해제했습니다",
  PRICE_JUMP_CLEARED: "가격 급변 격리 상태를 해제했습니다",
  RETURNED_TO_BASELINE_OR_NEW_DAY: "기준 가격으로 복귀했거나 새 거래일로 전환됨",
  SAME_DAY_PRICE_JUMP: "같은 거래일의 가격 급변 감지",
  NEW_REST_BAR_AND_FRESH_BOOK: "새 공식 분봉과 후속 체결·호가 확인",
  STALE_CLOSED_BAR: "최신 완료 캔들을 기다리고 있습니다",
  REPLAY_COMPLETE: "샘플 시세 재생이 끝났습니다",
  INVALID_OR_STALE_TICK: "잘못되었거나 오래된 시세를 제외했습니다",
  STALE_ORDERBOOK: "최신 매수·매도 호가를 기다립니다",
  INVALID_WS_FRAME: "잘못된 시세 메시지를 제외했습니다",
  API_ERROR: "토스 연결 오류가 발생했습니다",
  STOP_LOSS_ON_CLOSE: "종가 기준 손절",
  STOP_LOSS_ON_TRADE: "수신 체결가 기준 손절",
  TAKE_PROFIT_ON_TRADE: "수신 체결가 기준 목표 수익 도달",
  TRAILING_STOP_ON_TRADE: "수신 체결가 기준 추적 청산",
  TRAILING_STOP_ON_CLOSE: "종가 기준 추적 청산",
  REENTRY_COOLDOWN: "청산 후 재진입 대기",
  TAKE_PROFIT_ON_CLOSE: "종가 기준 목표 수익 도달",
  SESSION_END_EXIT: "장 마감 전 매도",
  MAX_DAILY_LOSS_EXIT: "일일 손실 한도로 매도",
  RESET_KILL_FIRST: "먼저 비상정지를 해제하세요",
  COMMAND_EXPIRED: "요청 시간이 만료되었습니다. 상태 확인 후 다시 실행하세요",
  FLATTEN_AND_CANCEL_BEFORE_STRATEGY_CHANGE:
    "보유 수량과 미체결 주문이 없는 상태에서 전략을 바꿀 수 있습니다",
  start: "자동매매 시작",
  stop: "자동매매 정지",
  pause: "신규 매수 일시정지",
  resume: "신규 매수 재개",
  cancel: "미체결 취소",
  kill: "비상정지",
  reset_kill: "비상정지 해제",
  strategy: "전략 변경",
  toggle_strategy: "전략 사용 설정",
};
export const ko = (value: string | null | undefined) =>
  value ? labels[value] || value : "—";
const phrases: Record<string, string> = {
  "PAPER worker started · all real broker writes disabled":
    "모의매매 엔진 시작 · 실제 주문 전송은 잠금 상태입니다",
  "Broker snapshot and orders reconciled · paper ledger separate":
    "실제 계좌·주문 조회 완료 · 모의매매 장부와 별도로 관리합니다",
  "Broker order event observed · paper ledger unchanged":
    "실제 계좌 주문 알림 수신 · 모의매매 장부에는 반영하지 않습니다",
  "PAPER ORDER EXPIRED · remaining quantity cancelled":
    "모의 주문 유효기간 만료 · 남은 수량 취소",
  "Invalid WebSocket frame quarantined": "잘못된 시세 메시지를 제외했습니다",
  "Signal at closed bar; earliest execution is next bar open plus costs.":
    "완료된 봉에서 판단하며, 가장 빠른 체결은 다음 봉 시가에 비용을 반영한 가격입니다.",
  "Volume participation estimated from completed next bar; queue/latency not modeled.":
    "다음 봉 거래량으로 참여율을 추정합니다. 실제 대기열·지연은 반영하지 않습니다.",
  "Stops evaluated on close; gap loss can exceed intended risk.":
    "손절은 종가 기준입니다. 가격이 급변하면 계획한 손실을 초과할 수 있습니다.",
  "No artificial final liquidation; final equity marks remaining position to last close.":
    "마지막 시점에 임의 청산하지 않으며 남은 보유분은 마지막 종가로 평가합니다.",
  "Adjusted bars, surviving fixed basket: selection/survivorship and corporate-action bias require review.":
    "조정주가·고정 종목 구성에 따른 선택 편향과 기업행사 영향을 별도로 검토해야 합니다.",
  "Estimated spread; commissions are scenario inputs, not verified account billing.":
    "호가 차이와 수수료는 연구 가정이며 실제 계좌 청구 금액을 검증한 값이 아닙니다.",
  "CAGR only for >=252 sessions; Sharpe/Sortino only for >=20 sessions.":
    "연평균 수익률은 252거래일, 샤프·소르티노 지수는 20거래일 이상일 때만 표시합니다.",
};
export function explain(value: string): string {
  if (phrases[value]) return phrases[value];
  if (labels[value]) return labels[value];
  return value
    .replace(/SOXL > VWAP/g, "SOXL 가격이 거래량 가중평균가보다 높음")
    .replace(/EMA 9 > EMA 20/g, "단기 평균가가 장기 평균가보다 높음")
    .replace(/Control applied: (\w+)/g, (_, x: string) => "설정 반영: " + ko(x))
    .replace(/EMERGENCY STOP LEVEL (\d)/g, "비상정지 $1단계")
    .replace(/ORDER BLOCKED · (\w+)/g, (_, x: string) => "주문 보류 · " + ko(x))
    .replace(/PAPER PRICE EXIT REQUIRED · (\w+)/g, (_, x: string) => "모의 청산 필요 · " + ko(x))
    .replace(/PAPER PRICE RISK CANCEL · protective exit pending/g, "보호 매도 준비를 위해 대기 모의 주문을 취소했습니다")
    .replace(/Feed (\w+)/g, (_, x: string) => "시세 " + ko(x))
    .replace(/\b(BUY|SELL)\b/g, (x) => ko(x))
    .replace(/PAPER SUBMITTED/g, "모의 주문 접수")
    .replace(/Invalid bar quarantined/g, "잘못된 캔들 제외")
    .replace(/\b(PRICE_JUMP_QUARANTINED|PRICE_JUMP_RECOVERED|PRICE_JUMP_CLEARED)\b/g, (x) => ko(x))
    .replace(/\b(RETURNED_TO_BASELINE_OR_NEW_DAY|SAME_DAY_PRICE_JUMP|NEW_REST_BAR_AND_FRESH_BOOK)\b/g, (x) => ko(x))
    .replace(/SYNTHETIC/g, "합성 데이터")
    .replace(/fee /g, "수수료 ");
}
