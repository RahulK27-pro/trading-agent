export type TradeSide = "BUY" | "SELL";

export type ProposalStatus =
  | "PENDING_APPROVAL"
  | "EXECUTING"
  | "APPROVED"
  | "REJECTED"
  | "EXPIRED"
  | "FAILED";

export type DecidedVia = "TELEGRAM" | "DASHBOARD" | "SCHEDULER" | "API";

export type ExecutedTradeStatus = "OPEN" | "CLOSED" | "CANCELLED" | "FAILED";

export interface WatchlistRow {
  id: string;
  symbol: string;
  company_name: string | null;
  isin: string;
  upstox_key: string | null;
  groww_symbol: string | null;
  exchange: string;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface ScannerReasoning {
  symbol?: string;
  isin?: string;
  upstox_key?: string;
  groww_symbol?: string;
  side_bias?: TradeSide;
  trigger_price?: number;
  vwap?: number;
  ema_9?: number;
  ema_21?: number;
  rsi_14?: number;
  volume?: number;
  volume_ma_20?: number;
  volume_ratio?: number;
  triggered_at?: string;
  reasons?: string[];
}

export interface TechnicalReasoning {
  approved?: boolean;
  side?: TradeSide;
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
  headlines?: string[];
  summary?: string;
}

export interface RiskReasoning {
  approved?: boolean;
  quantity?: number;
  capital_required?: number;
  risk_amount?: number;
  risk_reward?: number;
  available_margin?: number;
  open_positions_count?: number;
  daily_realized_pnl?: number;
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
  quantity: number;
  entry_price: number;
  stop_loss: number;
  target_price: number;
  risk_reward: number;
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
  quantity: number;
  entry_price: number;
  exit_price: number | null;
  stop_loss: number;
  target_price: number;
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
  market_session_active?: boolean;
  websocket_connected?: boolean;
  scheduler_running?: boolean;
  groww_authenticated?: boolean;
  active_watchlist_count?: number;
  timestamp_ist?: string;
  error?: string;
}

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
