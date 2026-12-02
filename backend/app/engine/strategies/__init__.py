"""Modular deterministic strategy evaluators and shared strategy contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Literal
from zoneinfo import ZoneInfo

from app.models import Candle

_IST = ZoneInfo("Asia/Kolkata")


@dataclass
class StrategySignal:
    """Deterministic signal produced by a single modular strategy evaluator."""

    side_bias: Literal["BUY", "SELL"]
    trade_type: Literal["SWING", "INTRADAY"]
    strategy_name: str
    is_episodic_pivot: bool = False
    suggested_stop: float | None = None
    suggested_target: float | None = None
    reasons: list[str] = field(default_factory=list)


@dataclass
class StrategyContext:
    """Deterministic market bar, indicator, and level snapshot for strategy evaluation."""

    symbol: str = ""
    now_t: time = field(default_factory=lambda: time(9, 30))
    session_date: date = field(default_factory=date.today)
    candles_1m: list[Candle] = field(default_factory=list)
    candles_5m: list[Candle] = field(default_factory=list)
    candles_15m: list[Candle] = field(default_factory=list)
    daily_candles: list[Candle] = field(default_factory=list)
    close_price: float = 0.0
    open_price: float = 0.0
    high_price: float = 0.0
    low_price: float = 0.0
    latest_volume: int = 0
    prior_volume: int = 0
    volume_ma_20: float = 0.0
    volume_ratio: float = 0.0
    vwap: float = 0.0
    vwap_slope: float = 0.0
    vwap_upper_2sd: float | None = None
    vwap_lower_2sd: float | None = None
    weekly_avwap: float | None = None
    ema_9: float = 0.0
    ema_21: float = 0.0
    rsi_14: float = 50.0
    adx_14_5m: float | None = None
    adx_14_daily: float | None = None
    gap_pct: float = 0.0
    rvol: float = 1.0
    orh: float | None = None
    orl: float | None = None
    pdh: float | None = None
    pdl: float | None = None
    cpr_pivot: float | None = None
    cpr_bc: float | None = None
    cpr_tc: float | None = None
    cpr_width_pct: float | None = None
    is_narrow_cpr: bool = False
    is_wide_cpr: bool = False
    virgin_cprs: list[tuple[float, float]] = field(default_factory=list)
    sma_5: float = 0.0
    sma_20: float = 0.0
    ema_20: float = 0.0
    sma_50: float = 0.0
    sma_150: float = 0.0
    sma_200: float = 0.0
    high_52w: float = 0.0
    low_52w: float = 0.0
    atr_14: float = 0.0
    atr_50: float = 0.0
    adr_pct: float = 0.0
    adr_points: float = 0.0
    rsi_2: float = 50.0
    range_1m_pct: float = 0.0
    rs_rating: float | None = None
    avg_daily_volume_20: int = 0
    feature_flags: dict[str, bool] = field(default_factory=dict)
    nifty_above_20_ema: bool = True
    nifty_above_50_ema: bool = True
    ema_9_5m: float = 0.0
    ema_21_5m: float = 0.0
    rsi_14_5m: float = 50.0
    volume_ratio_5m: float = 1.0
    consumed_virgin_cprs: set[tuple[float, float]] = field(default_factory=set)


def to_ist_date(dt: datetime) -> date:
    """Return the IST calendar date for a naive or timezone-aware timestamp."""
    if dt.tzinfo is None:
        return dt.date()
    return dt.astimezone(_IST).date()


def prior_bars_high(ctx: StrategyContext, lookback: int = 5) -> float | None:
    """Return the highest high over the prior `lookback` bars before the current bar."""
    intraday = ctx.candles_5m or ctx.candles_1m
    if len(intraday) >= 2:
        prior = intraday[:-1][-lookback:]
        return max(float(bar.high) for bar in prior)

    if ctx.daily_candles:
        prior_daily = [
            bar for bar in ctx.daily_candles if to_ist_date(bar.timestamp) < ctx.session_date
        ]
        if prior_daily:
            return max(float(bar.high) for bar in prior_daily[-lookback:])

    return None


from .intraday_cpr_pdh import evaluate_intraday_cpr_pdh  # noqa: E402
from .intraday_orb_vwap import evaluate_intraday_orb_vwap  # noqa: E402
from .swing_darvas import evaluate_swing_darvas  # noqa: E402
from .swing_ep_pead import evaluate_swing_ep_pead  # noqa: E402
from .swing_pullback import evaluate_swing_pullback  # noqa: E402
from .swing_vcp_sepa import evaluate_swing_vcp_sepa  # noqa: E402

__all__ = [
    "StrategyContext",
    "StrategySignal",
    "evaluate_intraday_cpr_pdh",
    "evaluate_intraday_orb_vwap",
    "evaluate_swing_darvas",
    "evaluate_swing_ep_pead",
    "evaluate_swing_pullback",
    "evaluate_swing_vcp_sepa",
    "prior_bars_high",
    "to_ist_date",
]
