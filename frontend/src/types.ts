export interface Bar {
  symbol: string;
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  source: string;
}
export interface Trade {
  id: string;
  symbol: string;
  strategy: string;
  quantity: number;
  entry_time: string;
  exit_time: string;
  entry: number;
  exit: number;
  gross_pnl: number;
  net_pnl: number;
  fees: number;
  slippage: number;
  return_pct: number;
  holding_minutes: number;
  entry_reason: string[];
  exit_reason: string[];
}
export interface Order {
  id: string;
  client_order_id: string;
  created: string;
  symbol: string;
  side: string;
  type: string;
  quantity: number;
  filled: number;
  average_fill: number;
  status: string;
  strategy: string;
  mode: string;
  limit_price: number | null;
}
export interface Fill {
  decision?: Decision;
  fill_delay_ms?: number;
  shortfall_bps?: number;
  id: string;
  time: string;
  side: string;
  price: number;
  quantity: number;
  fees: number;
  reason: string[];
  strategy: string;
}
export interface Log {
  time: string;
  category: string;
  message: string;
}
export interface Quote {
  price: number;
  change_pct: number | null;
  bid?: number;
  ask?: number;
  volume: number;
  time: string;
  spread_estimated: boolean;
}
export interface Signal {
  strategy_name: string;
  signal: string;
  signal_score: number;
  reason: string[];
  indicators: Record<string, number | string | boolean | null>;
  timestamp: string;
}
export interface Curve {
  time: string;
  equity: number;
  price: number;
}
export interface Config {
  max_position_pct: number;
  max_daily_loss: number;
  max_risk_per_trade: number;
  max_trades_per_day: number;
  max_consecutive_losses: number;
  stop_loss_pct: number;
  take_profit_pct: number;
  stale_seconds: number;
  buy_commission: number;
  sell_commission: number;
  sec_fee: number;
  slippage_bps: number;
  spread_bps: number;
  allow_kill_liquidation: boolean;
}
export interface State {
  decision?: Decision;
  decision_history?: {
    timestamp: string;
    signal: string;
    buy_score: number | null;
    blocked: string | null;
    reasons: string[];
  }[];
  execution_mode?: string;
  microstructure?: Microstructure;
  live?: LiveState;
  ready: boolean;
  mode: string;
  source: string;
  engine_online: boolean;
  running: boolean;
  paused: boolean;
  kill_level: number;
  toss_status: string;
  ws_status: string;
  heartbeat: string;
  market_time: string | null;
  tick_age: number | null;
  last_block: string | null;
  strategy: string;
  enabled_strategies: string[];
  daily_entries: number;
  consecutive_losses: number;
  market: { open: boolean; minutes_left: number; day: string };
  account: {
    equity: number;
    cash: number;
    buying_power: number;
    invested: number;
    unrealized: number;
    daily_pnl: number;
    daily_return: number;
    realized: number;
    fees: number;
    today_fees: number;
  };
  position: {
    quantity: number;
    average_price: number;
    strategy: string;
    entry_fees: number;
  };
  risk: {
    held_quantity?: number;
    pending_buy_quantity?: number;
    projected_quantity?: number;
    projected_notional?: number;
    daily_loss_pct: number;
    position_pct: number;
    trade_risk_pct: number;
  };
  config: Config;
  quotes: Record<string, Quote>;
  signal: Signal | null;
  bars: Bar[];
  orders: Order[];
  fills: Fill[];
  trades: Trade[];
  logs: Log[];
  equity_curve: Curve[];
  broker_account: {
    source: string;
    updated: string;
    buying_power: { cashBuyingPower: string } | null;
    holdings: {
      items: {
        symbol: string;
        name: string;
        quantity: string;
        averagePurchasePrice: string;
        lastPrice: string;
      }[];
    } | null;
    commissions: { marketCountry: string; commissionRate: string }[] | null;
  } | null;
}
export interface LiveLimits {
  budget_usd: number;
  max_order_usd: number;
  max_daily_loss_usd: number;
  max_shares: number;
  max_entries: number;
  strategy: string;
}
export interface LiveState {
  available: boolean;
  worker_online: boolean;
  armed: boolean;
  paused: boolean;
  phase: string;
  account_mask: string | null;
  available_usd: number | null;
  actual_quantity: number | null;
  quantity: number;
  basis: number;
  realized: number;
  unrealized: number;
  daily_pnl: number;
  daily_entries: number;
  daily_halted: boolean;
  fees_pending: boolean;
  fees: number;
  limits: LiveLimits | null;
  sync_at: string | null;
  last_error: string | null;
  block: string | null;
  orders: {
    broker_response_ms?: number;
    fill_observation_delay_ms?: number;
    id: string;
    created: string;
    side: string;
    quantity: number;
    filled: number;
    status: string;
    limit_price: number;
    average_fill: number;
    cancel_error?: string;
    cancel_order_id?: string;
  }[];
}
export interface Metrics {
  total_return_pct: number;
  net_pnl: number;
  realized_pnl: number;
  gross_pnl: number;
  fees: number;
  slippage_cost: number;
  total_trades: number;
  win_rate: number | null;
  expectancy: number | null;
  profit_factor: number | null;
  max_drawdown_pct: number;
  sharpe: number | null;
  sortino: number | null;
  cagr: number | null;
  edge_conclusion: string;
  expectancy_ci95_day_bootstrap: number[] | null;
  daily_pnl: { date: string; pnl: number }[];
  drawdown: { time: string; value: number }[];
}
export interface AssetStudyRow {
  id: string; label: string; symbol: string; net_pnl: number; return_pct: number;
  max_drawdown_pct: number; loss_days: number; worst_day: number; without_best_day: number;
  trades: number; fees: number; rejection_reasons?: string[];
  entry_quantities: number[]; average_entry_notional: number;
}
export interface AssetStudy {
  dates: Record<"train" | "week" | "day", string[]>;
  rows: {symbol: string; id: string; label: string; train: AssetStudyRow; week: AssetStudyRow; day: AssetStudyRow}[];
  selection: {selected: Record<string, string>; joint: {symbol?: string; id: string}};
  training_stress: AssetStudyRow[];
  validation_stress: {week: AssetStudyRow[]; day: AssetStudyRow[]};
  context_symbols: Record<string, string[]>;
  capital_usd: number; warning: string; selection_rule: string; joint_rule: string;
}
export interface ResearchResult {
  laoer_comparison?: import("./LaoerComparison").LaoerStudy;
  asset_comparison?: AssetStudy;
  strategy_comparison?: {
    cross_period?: {
      warning: string;
      passed_research_gate: boolean;
      frozen: { period: string; net_pnl: number; return_pct: number; trades: number; stress_net_pnl: number }[];
      rows: { id: string; label: string; selection_net_pnl: number; earlier_net_pnl: number; later_net_pnl: number }[];
    };
    winner_id: string;
    winner_label: string;
    selection_basis: string;
    assumptions: string[];
    manifest_sha256: string;
    benchmarks?: {
      id: string;
      label: string;
      net_pnl: number;
      return_pct: number;
      fees: number;
    }[];
    results: {
      id: string;
      label: string;
      net_pnl: number;
      return_pct: number;
      max_drawdown_pct: number;
      trades: number;
      fees: number;
      win_rate: number | null;
      open_quantity: number;
    }[];
  };
  execution_comparison?: {
    results: ExecutionComparison[];
    signal_count: number;
    signal_sha256: string;
    conclusion: string;
    assumptions: string[];
  };
  metrics: Metrics;
  trades: Trade[];
  curve: Curve[];
  strategy: string;
  source: string;
  dataset_sha256: string;
  assumptions: string[];
  benchmark_gross_return_pct: Record<string, number>;
  sensitivity?: { slippage_bps: number; metrics: Metrics }[];
  walk_forward?: {
    folds: {
      train_dates: string[];
      test_dates: string[];
      selected_threshold: number;
      test_metrics: Metrics;
      candidates: { threshold: number; net_pnl: number; trades: number }[];
    }[];
    holdout: { metrics: Metrics };
    locked_threshold: number;
    warning: string;
  };
}
export interface Job {
  request?: {
    dataset: string;
    strategy: string;
    analysis: string;
    execution_mode?: string;
    initial_capital: number;
    commission: number;
    slippage_bps: number;
    threshold: number;
    start?: string | null;
    end?: string | null;
  };
  id: string;
  status: string;
  error?: string;
  result?: ResearchResult;
}

export interface Microstructure {
  quote_valid: boolean;
  bid: number | null;
  ask: number | null;
  mid: number | null;
  spread_bps: number | null;
  bid_size: number | null;
  ask_size: number | null;
  book_imbalance: number | null;
  estimated_cvd: number | null;
  estimated_flow_ratio: number | null;
  flow_coverage: number | null;
  quote_age_ms: number | null;
  data_latency_ms: number | null;
  depth: Record<
    string,
    {
      available: boolean;
      bid: number | null;
      ask: number | null;
      imbalance: number | null;
    }
  >;
}
export interface Decision {
  timestamp: string;
  signal: string;
  buy_score: number | null;
  sell_score: number | null;
  regime: string;
  reasons: string[];
  blocked: string | null;
  expected_move_bps: number | null;
  estimated_cost_bps: number | null;
  edge_bps: number | null;
  spread_estimated?: boolean;
  context: Record<string, Record<string, number> | null>;
  micro: Microstructure;
  contributions: Record<string, number>;
  latency: Record<string, number>;
}
export interface ExecutionComparison {
  mode: string;
  order_intents: number;
  fill_rate_pct: number | null;
  full_fill_rate_pct: number | null;
  miss_rate_pct: number | null;
  average_entry_price: number | null;
  average_shortfall_bps: number | null;
  average_fill_delay_ms: number | null;
  spread_cost: number;
  fees: number;
  missed_opportunity_60s_usd: number;
  net_pnl: number;
  expectancy: number | null;
  max_drawdown_pct: number;
  average_holding_minutes: number | null;
  open_quantity: number;
  by_regime: { regime: string; net_pnl: number; exits: number }[];
}
