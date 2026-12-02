export type TradeSide = "BUY" | "SELL";

export type TradeType = "SWING" | "INTRADAY";

export type ProductType = "CNC" | "MIS";

export type TradingMode = "ACTIVE" | "PAUSED" | "LOCKED_DAILY";

export type ProposalStatus =
  | "PENDING_APPROVAL"
  | "EXECUTING"
  | "APPROVED"
  | "REJECTED"
  | "EXPIRED"
  | "FAILED";

export type DecidedVia = "TELEGRAM" | "DASHBOARD" | "SCHEDULER" | "API";

export type ExecutedTradeStatus = "OPEN" | "CLOSED" | "CANCELLED" | "FAILED";

export interface SystemStateRow {
  id: string;
  trading_mode: TradingMode;
  paused_reason: string | null;
  account_equity: number;
  peak_equity: number;
  last_close_equity: number;
  daily_realized_pnl: number;
  consecutive_losses: number;
  daily_swing_entries: number;
  daily_intraday_entries: number;
  last_trading_date: string | null;
  updated_at: string;
}

export interface WatchlistRow {
  id: string;
  symbol: string;
  company_name: string | null;
  isin: string;
  upstox_key: string | null;
  groww_symbol: string | null;
  exchange: string;
  is_active: boolean;
  next_earnings_date?: string | null;
  is_nifty_200?: boolean;
  is_asm_gsm?: boolean;
  is_frozen?: boolean;
  freeze_reason?: string | null;
  created_at: string;
  updated_at: string;
}

export interface ScannerReasoning {
  symbol?: string;
  isin?: string;
  upstox_key?: string;
  groww_symbol?: string;
  side_bias?: TradeSide;
  trade_type?: TradeType;
  strategy_name?: string;
  trigger_price?: number;
  vwap?: number;
  ema_9?: number;
  ema_21?: number;
  rsi_14?: number;
  volume?: number;
  volume_ma_20?: number;
  volume_ratio?: number;
  rvol?: number;
  gap_pct?: number;
  adr_pct?: number;
  adr_points?: number;
  atr_14?: number;
  orh?: number | null;
  orl?: number | null;
  is_episodic_pivot?: boolean;
  triggered_at?: string;
  reasons?: string[];
}

export interface TechnicalReasoning {
  approved?: boolean;
  side?: TradeSide;
  strategy_name?: string;
  is_episodic_pivot?: boolean;
  confidence?: number;
  entry_price?: number;
  stop_loss?: number;
  target_price?: number;
  nifty_trend?: string;
  setup_quality?: string;
  summary?: string;
  support_level?: number;
  resistance_level?: number;
}

export interface NewsReasoning {
  approved?: boolean;
  sentiment?: string;
  risk_flag?: string;
  days_to_earnings?: number | null;
  corporate_action_detected?: boolean;
  corporate_action_detail?: string | null;
  headlines?: string[];
  summary?: string;
}

export interface RiskReasoning {
  approved?: boolean;
  trade_type?: TradeType;
  product_type?: ProductType;
  quantity?: number;
  capital_required?: number;
  risk_amount?: number;
  risk_reward?: number;
  estimated_fees?: number;
  net_risk_reward?: number;
  available_margin?: number;
  open_positions_count?: number;
  daily_realized_pnl?: number;
  consecutive_losses?: number;
  rejection_reason?: string | null;
}

export interface AgentReasoning {
  scanner?: ScannerReasoning;
  technical?: TechnicalReasoning;
  news?: NewsReasoning;
  risk?: RiskReasoning;
  [key: string]: unknown;
}

export interface TradeProposalRow {
  id: string;
  symbol: string;
  isin: string | null;
  upstox_key: string | null;
  groww_symbol: string | null;
  side: TradeSide;
  trade_type?: TradeType;
  product_type?: ProductType;
  strategy_name?: string | null;
  quantity: number;
  entry_price: number;
  stop_loss: number;
  target_price: number;
  risk_reward: number;
  estimated_fees?: number;
  net_risk_reward?: number | null;
  adr_points?: number | null;
  status: ProposalStatus;
  rejection_reason: string | null;
  agent_reasoning: AgentReasoning;
  expires_at: string;
  decided_at: string | null;
  decided_via: DecidedVia | null;
  created_at: string;
}

export interface ExecutedTradeRow {
  id: string;
  proposal_id: string | null;
  symbol: string;
  groww_symbol: string | null;
  side: TradeSide;
  trade_type?: TradeType;
  product_type?: ProductType;
  strategy_name?: string | null;
  quantity: number;
  entry_price: number;
  exit_price: number | null;
  stop_loss: number;
  initial_stop_loss?: number | null;
  target_price: number;
  estimated_fees?: number;
  breakeven_locked?: boolean;
  exit_reason?: string | null;
  is_paper_trade: boolean;
  groww_order_id: string | null;
  gtt_order_id: string | null;
  status: ExecutedTradeStatus;
  pnl: number;
  metadata: Record<string, unknown>;
  executed_at: string;
  closed_at: string | null;
}

export interface BackendHealth {
  ok?: boolean;
  offline?: boolean;
  status?: string;
  paper_trading?: boolean;
  trading_mode?: TradingMode;
  market_session_active?: boolean;
  websocket_connected?: boolean;
  scheduler_running?: boolean;
  groww_authenticated?: boolean;
  active_watchlist_count?: number;
  screened_keys_count?: number;
  daily_realized_pnl?: number;
  consecutive_losses?: number;
  peak_equity?: number;
  account_tier?: string;
  market_regime?: number;
  regime_label?: string;
  size_throttle?: number;
  india_vix?: number | null;
  timestamp_ist?: string;
  error?: string;
}

export type HealthResponse = BackendHealth;

export interface ProposalActionResponse {
  proposal_id: string;
  status: ProposalStatus | string;
  message: string;
  executed_trade_id?: string | null;
  groww_order_id?: string | null;
  is_paper_trade?: boolean | null;
  slippage_pct?: number | null;
  detail?: string;
}

export interface RadarCandidate {
  symbol: string;
  upstox_key: string;
  ltp: number;
  likely_side?: TradeSide | null;
  likely_trade_type: TradeType;
  likely_setup: string;
  readiness_score: number;
  rvol: number;
  adr_pct: number;
  gap_pct: number;
  vwap: number | null;
  vwap_dist_pct: number | null;
  bars_1m: number;
  min_bars_required: number;
  blocker: string;
}

export interface Gate3RejectionRecord {
  symbol: string;
  trade_type: TradeType;
  strategy_name: string;
  stage: string;
  reason: string;
  rejected_at: string;
}

export interface RadarResponse {
  ok?: boolean;
  offline?: boolean;
  error?: string;
  market_open_day?: boolean;
  holiday_reason?: string | null;
  window_code?: string;
  window_label?: string;
  next_window_label?: string | null;
  nifty_above_20_ema?: boolean;
  nifty_above_50_ema?: boolean;
  screened_count?: number;
  warmed_up_count?: number;
  screened_symbols?: string[];
  candidates?: RadarCandidate[];
  recent_rejections?: Gate3RejectionRecord[];
  gate_counts?: Record<string, number>;
  account_tier?: string;
  market_regime?: number;
  regime_label?: string;
  size_throttle?: number;
  india_vix?: number | null;
  timestamp_ist?: string;
}
