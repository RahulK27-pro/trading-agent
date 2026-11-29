"""Shared Pydantic contracts and domain models across backend modules."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field


TradeSide = Literal["BUY", "SELL"]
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


class ScannerTrigger(BaseModel):
    """Deterministic technical breakout signal emitted by quant_scanner."""

    symbol: str
    isin: str | None = None
    upstox_key: str
    groww_symbol: str | None = None
    side_bias: TradeSide
    trigger_price: float
    vwap: float
    ema_9: float
    ema_21: float
    rsi_14: float
    volume: int
    volume_ma_20: float
    volume_ratio: float
    triggered_at: datetime
    reasons: list[str] = Field(default_factory=list)


class TechnicalPrediction(BaseModel):
    """Structured output schema for Technical & Market Prediction Agent."""

    approved: bool
    side: TradeSide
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
    headlines: list[str] = Field(default_factory=list)
    summary: str


class RiskAssessment(BaseModel):
    """Output of deterministic Risk Manager checks."""

    approved: bool
    quantity: int = Field(ge=0)
    capital_required: float = Field(ge=0.0)
    risk_amount: float = Field(ge=0.0)
    risk_reward: float = Field(ge=0.0)
    available_margin: float = Field(ge=0.0)
    open_positions_count: int = Field(ge=0)
    daily_realized_pnl: float = 0.0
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
    quantity: int
    entry_price: float
    stop_loss: float
    target_price: float
    risk_reward: float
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
    market_session_active: bool
    websocket_connected: bool
    scheduler_running: bool
    groww_authenticated: bool
    active_watchlist_count: int
    timestamp_ist: str
