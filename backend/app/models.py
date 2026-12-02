"""Shared Pydantic contracts and domain models across backend modules."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


TradeSide = Literal["BUY", "SELL"]
TradeTypeStr = Literal["SWING", "INTRADAY"]
ProductTypeStr = Literal["CNC", "MIS"]
TradingModeStr = Literal["ACTIVE", "PAUSED", "LOCKED_DAILY"]
ProposalStatus = Literal[
    "PENDING_APPROVAL",
    "EXECUTING",
    "APPROVED",
    "REJECTED",
    "EXPIRED",
    "FAILED",
]


class Candle(BaseModel):
    """OHLCV bar in IST or UTC."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int = 0


class DailyStockStats(BaseModel):
    """Pre-computed daily indicators cached pre-market or refreshed intraday."""

    symbol: str
    upstox_key: str
    ltp: float = 0.0
    prev_close: float = 0.0
    adr_pct: float = 0.0
    adr_points: float = 0.0
    atr_14: float = 0.0
    avg_daily_volume_20: int = 0
    sma_5: float = 0.0
    sma_10: float = 0.0
    sma_20: float = 0.0
    ema_20: float = 0.0
    sma_50: float = 0.0
    sma_150: float = 0.0
    sma_200: float = 0.0
    high_52w: float = 0.0
    rsi_2: float = 50.0
    above_50_dma: bool = False
    above_200_dma: bool = False
    ema_200: float = 0.0
    atr_50: float = 0.0
    low_52w: float = 0.0
    range_1m_pct: float = 0.0
    pdh: float = 0.0  # Previous Day High
    pdl: float = 0.0  # Previous Day Low
    pdc: float = 0.0  # Previous Day Close
    cpr_pivot: float = 0.0
    cpr_bc: float = 0.0
    cpr_tc: float = 0.0
    cpr_width_pct: float = 0.0
    is_narrow_cpr: bool = False  # cpr_width_pct < 0.25%
    is_wide_cpr: bool = False  # cpr_width_pct > 0.50%
    virgin_cprs: list[tuple[float, float]] = Field(
        default_factory=list
    )  # untouched prior 1-3d (bc, tc) bands
    weekly_avwap: float = 0.0
    upper_circuit_limit: float = 0.0
    lower_circuit_limit: float = 0.0
    circuit_band_pct: float | None = None
    computed_at: datetime | None = None


class SystemStateRecord(BaseModel):
    """Persistent operational state and circuit breakers (`public.system_state`)."""

    id: str = "default"
    trading_mode: TradingModeStr = "ACTIVE"
    paused_reason: str | None = None
    account_equity: float = 2000.0
    peak_equity: float = 2000.0
    last_close_equity: float = 2000.0
    daily_realized_pnl: float = 0.0
    consecutive_losses: int = 0
    daily_swing_entries: int = 0
    daily_intraday_entries: int = 0
    last_trading_date: date | None = None
    updated_at: datetime | None = None


class WatchlistItem(BaseModel):
    """Row from Supabase `watchlist` table."""

    id: str
    symbol: str
    company_name: str | None = None
    isin: str
    upstox_key: str | None = None
    groww_symbol: str | None = None
    exchange: str = "NSE"
    is_active: bool = True
    next_earnings_date: date | None = None
    is_nifty_200: bool = True
    is_asm_gsm: bool = False
    is_frozen: bool = False
    freeze_reason: str | None = None
    sector: str | None = None
    is_esm: bool = False
    is_t2t: bool = False
    promoter_pledge_pct: float | None = None


class ScannerTrigger(BaseModel):
    """Deterministic technical breakout signal emitted by quant_scanner."""

    symbol: str
    isin: str | None = None
    upstox_key: str
    groww_symbol: str | None = None
    side_bias: TradeSide
    trade_type: TradeTypeStr = "INTRADAY"
    strategy_name: str = "ORB"
    trigger_price: float
    vwap: float
    ema_9: float
    ema_21: float
    rsi_14: float
    volume: int
    volume_ma_20: float
    volume_ratio: float
    rvol: float = 1.0
    gap_pct: float = 0.0
    adr_pct: float = 0.0
    adr_points: float = 0.0
    atr_14: float = 0.0
    orh: float | None = None
    orl: float | None = None
    is_episodic_pivot: bool = False
    triggered_at: datetime
    reasons: list[str] = Field(default_factory=list)


class TechnicalPrediction(BaseModel):
    """Structured output schema for Technical & Market Prediction Agent."""

    approved: bool
    side: TradeSide
    strategy_name: str = "ORB"
    is_episodic_pivot: bool = False
    confidence: float = Field(ge=0.0, le=1.0)
    entry_price: float = Field(ge=0.01)
    stop_loss: float = Field(ge=0.01)
    target_price: float = Field(ge=0.01)
    nifty_trend: Literal["BULLISH", "BEARISH", "SIDEWAYS"]
    setup_quality: Literal["CLEAN_BREAKOUT", "PULLBACK", "FAKEOUT_RISK", "WEAK"]
    summary: str
    support_level: float | None = None
    resistance_level: float | None = None


class NewsSentimentResult(BaseModel):
    """Structured output schema for News & Sentiment Agent."""

    approved: bool
    sentiment: Literal["POSITIVE", "NEUTRAL", "NEGATIVE"]
    risk_flag: Literal["NONE", "EARNINGS_IMMINENT", "ADVERSE_NEWS", "REGULATORY"]
    days_to_earnings: int | None = None
    corporate_action_detected: bool = False
    corporate_action_detail: str | None = None
    headlines: list[str] = Field(default_factory=list)
    summary: str


class RiskAssessment(BaseModel):
    """Output of deterministic Risk & Anti-Loss Manager checks."""

    approved: bool
    trade_type: TradeTypeStr = "INTRADAY"
    product_type: ProductTypeStr = "MIS"
    quantity: int = Field(ge=0)
    capital_required: float = Field(ge=0.0)
    risk_amount: float = Field(ge=0.0)
    risk_reward: float = Field(ge=0.0)
    estimated_fees: float = Field(ge=0.0)
    net_risk_reward: float = Field(ge=0.0)
    available_margin: float = Field(ge=0.0)
    open_positions_count: int = Field(ge=0)
    daily_realized_pnl: float = 0.0
    consecutive_losses: int = Field(default=0, ge=0)
    rejection_reason: str | None = None


class AgentReasoning(BaseModel):
    """JSONB structure stored in `trade_proposals.agent_reasoning`."""

    scanner: ScannerTrigger
    technical: TechnicalPrediction
    news: NewsSentimentResult
    risk: RiskAssessment


class TradeProposalRecord(BaseModel):
    """Canonical representation of a `trade_proposals` row."""

    id: str
    symbol: str
    isin: str | None = None
    upstox_key: str | None = None
    groww_symbol: str | None = None
    side: TradeSide
    trade_type: TradeTypeStr = "INTRADAY"
    product_type: ProductTypeStr = "MIS"
    strategy_name: str | None = None
    quantity: int
    entry_price: float
    stop_loss: float
    target_price: float
    risk_reward: float
    estimated_fees: float = 13.20
    net_risk_reward: float | None = None
    adr_points: float | None = None
    status: ProposalStatus = "PENDING_APPROVAL"
    rejection_reason: str | None = None
    agent_reasoning: dict[str, Any] = Field(default_factory=dict)
    expires_at: datetime
    decided_at: datetime | None = None
    decided_via: str | None = None
    created_at: datetime | None = None


class ExecutionResult(BaseModel):
    """Result returned by `groww_exec.execute_order`."""

    success: bool
    is_paper_trade: bool
    groww_order_id: str | None = None
    gtt_order_id: str | None = None
    filled_price: float
    quantity: int
    message: str
    executed_trade_id: str | None = None


class ProposalActionRequest(BaseModel):
    """Optional metadata payload for approve/reject API calls."""

    decided_via: Literal["TELEGRAM", "DASHBOARD", "API"] = "API"
    reason: str | None = None


class ProposalActionResponse(BaseModel):
    """Response returned by POST /api/proposals/{id}/approve and /reject."""

    proposal_id: str
    status: ProposalStatus
    message: str
    executed_trade_id: str | None = None
    groww_order_id: str | None = None
    is_paper_trade: bool | None = None
    slippage_pct: float | None = None


class HealthResponse(BaseModel):
    """Response returned by GET /api/health."""

    status: Literal["ok", "degraded"]
    paper_trading: bool
    trading_mode: TradingModeStr = "ACTIVE"
    market_session_active: bool
    websocket_connected: bool
    scheduler_running: bool
    groww_authenticated: bool
    active_watchlist_count: int
    screened_keys_count: int = 0
    daily_realized_pnl: float = 0.0
    consecutive_losses: int = 0
    peak_equity: float = 2000.0
    account_tier: str = "PHASE_1"
    market_regime: int = 2
    regime_label: str = "Neutral / Rotational"
    size_throttle: float = 1.0
    india_vix: float | None = None
    timestamp_ist: str


class RadarCandidate(BaseModel):
    """In-memory developing setup candidate for the Scanner Radar UI."""

    symbol: str
    upstox_key: str
    ltp: float
    likely_side: TradeSide | None = None
    likely_trade_type: TradeTypeStr
    likely_setup: str
    readiness_score: float = Field(ge=0.0, le=100.0)
    rvol: float = 0.0
    adr_pct: float = 0.0
    gap_pct: float = 0.0
    vwap: float | None = None
    vwap_dist_pct: float | None = None
    bars_1m: int = 0
    min_bars_required: int = 21
    blocker: str


class Gate3RejectionRecord(BaseModel):
    """Recent Gate 2 trigger that was rejected during Gate 3 / operational checks."""

    symbol: str
    trade_type: TradeTypeStr
    strategy_name: str
    stage: str
    reason: str
    rejected_at: datetime


class RadarResponse(BaseModel):
    """Response returned by GET /api/radar using cached in-memory state only."""

    market_open_day: bool
    holiday_reason: str | None = None
    window_code: str
    window_label: str
    next_window_label: str | None = None
    nifty_above_20_ema: bool = False
    nifty_above_50_ema: bool = False
    screened_count: int = 0
    warmed_up_count: int = 0
    screened_symbols: list[str] = Field(default_factory=list)
    candidates: list[RadarCandidate] = Field(default_factory=list)
    recent_rejections: list[Gate3RejectionRecord] = Field(default_factory=list)
    gate_counts: dict[str, int] = Field(default_factory=dict)
    account_tier: str = "PHASE_1"
    market_regime: int = 2
    regime_label: str = "Neutral / Rotational"
    size_throttle: float = 1.0
    india_vix: float | None = None
    timestamp_ist: str
