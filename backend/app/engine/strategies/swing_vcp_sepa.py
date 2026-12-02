"""Swing VCP / Minervini SEPA Stage-2 breakout evaluator."""

from __future__ import annotations

from datetime import time

from . import StrategyContext, StrategySignal, prior_bars_high

_MORNING_START = time(9, 30)
_MORNING_END = time(10, 15)
_CLOSE_START = time(15, 0)
_CLOSE_END = time(15, 15)
_MIN_VOLUME_RATIO = 1.5
_MAX_ATR_PCT = 0.05
_MIN_RANGE_1M_CAP_PCT = 15.0
_MAX_RANGE_1M_CAP_PCT = 22.0
_RANGE_1M_ADR_MULT = 6.0
_MIN_RS_RATING = 70.0
_SWING_STOP_ADR_MULT = 0.85
_SWING_STOP_MIN_PCT = 0.02
_SWING_STOP_MAX_ADR_MULT = 0.95


def _passes_stage2_trend(ctx: StrategyContext) -> bool:
    """Return True when Minervini Stage-2 moving-average and 52-week alignment holds."""
    close = ctx.close_price
    if not (close > ctx.sma_50 > ctx.sma_150 > ctx.sma_200 > 0.0):
        return False
    if ctx.high_52w <= 0.0 or close < 0.75 * ctx.high_52w:
        return False
    if ctx.low_52w > 0.0 and close < 1.30 * ctx.low_52w:
        return False
    if ctx.rs_rating is not None and ctx.rs_rating < _MIN_RS_RATING:
        return False
    return True


def _passes_vcp_contraction(ctx: StrategyContext) -> bool:
    """Return True when ATR and 1-month range confirm volatility contraction."""
    close = ctx.close_price
    if close <= 0.0:
        return False
    if ctx.atr_14 > 0.0 and (ctx.atr_14 / close) >= _MAX_ATR_PCT:
        return False
    if ctx.atr_14 > 0.0 and ctx.atr_50 > 0.0 and ctx.atr_14 >= ctx.atr_50:
        return False
    max_range_1m_pct = min(
        _MAX_RANGE_1M_CAP_PCT,
        max(_MIN_RANGE_1M_CAP_PCT, ctx.adr_pct * _RANGE_1M_ADR_MULT),
    )
    if ctx.range_1m_pct > 0.0 and ctx.range_1m_pct > max_range_1m_pct:
        return False
    return True


def _detect_pivot_breakout(ctx: StrategyContext) -> str | None:
    """Return pivot breakout reason if price breaks out inside a valid VCP window."""
    close = ctx.close_price
    if _MORNING_START <= ctx.now_t <= _MORNING_END:
        if ctx.orh is not None and ctx.orh > 0.0 and close > ctx.orh:
            return f"ORH breakout ({close:.2f} > {ctx.orh:.2f})"
    if _CLOSE_START <= ctx.now_t <= _CLOSE_END:
        prior_high = prior_bars_high(ctx, lookback=5)
        if prior_high is not None and close > prior_high:
            return f"Daily-close 5-bar pivot breakout ({close:.2f} > {prior_high:.2f})"
    return None


def evaluate_swing_vcp_sepa(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate Minervini SEPA Stage-2 + quantitative VCP pivot breakout."""
    if not _passes_stage2_trend(ctx):
        return None
    if not _passes_vcp_contraction(ctx):
        return None
    if ctx.volume_ratio < _MIN_VOLUME_RATIO or ctx.close_price <= ctx.open_price:
        return None
    if ctx.vwap > 0.0 and ctx.close_price <= ctx.vwap:
        return None

    pivot_reason = _detect_pivot_breakout(ctx)
    if pivot_reason is None:
        return None

    close = ctx.close_price
    stop_dist = max(ctx.adr_points * _SWING_STOP_ADR_MULT, close * _SWING_STOP_MIN_PCT)
    if ctx.adr_points > 0.0:
        stop_dist = min(stop_dist, ctx.adr_points * _SWING_STOP_MAX_ADR_MULT)
    stop = round(max(0.01, close - stop_dist), 2) if close > 0.0 else None

    target = round(close + 2.5 * (close - stop), 2) if stop is not None and close > stop else None

    reasons = [
        "SEPA Stage-2 alignment (Close > 50 > 150 > 200 SMA, within 25% of 52W high)",
        "Quantitative VCP contraction confirmed",
        pivot_reason,
        f"Volume surge {ctx.volume_ratio:.2f}x",
    ]
    if ctx.rs_rating is not None:
        reasons.append(f"RS Rating {ctx.rs_rating:.1f} >= 70")

    return StrategySignal(
        side_bias="BUY",
        trade_type="SWING",
        strategy_name="VCP SEPA",
        is_episodic_pivot=False,
        suggested_stop=stop,
        suggested_target=target,
        reasons=reasons,
    )
