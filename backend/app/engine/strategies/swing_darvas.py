"""Swing Darvas Box 52-week-high consolidation breakout evaluator."""

from __future__ import annotations

from . import StrategyContext, StrategySignal, to_ist_date

_MIN_PRIOR_BARS = 4
_BOX_SESSIONS = 3
_MAX_BOX_WIDTH_PCT = 0.15
_MIN_VOLUME_RATIO = 1.5
_MIN_52W_HIGH_RATIO = 0.95


def evaluate_swing_darvas(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate Darvas Box breakout near 52-week highs."""
    if not ctx.feature_flags.get("DARVAS_BOX", True):
        return None

    close = ctx.close_price
    if close <= 0.0 or ctx.high_52w <= 0.0:
        return None
    if close < _MIN_52W_HIGH_RATIO * ctx.high_52w:
        return None
    if close <= ctx.open_price or ctx.volume_ratio < _MIN_VOLUME_RATIO:
        return None

    prior_daily = [
        bar for bar in ctx.daily_candles if to_ist_date(bar.timestamp) < ctx.session_date
    ]
    if len(prior_daily) < _MIN_PRIOR_BARS:
        return None

    box_bars = prior_daily[-_BOX_SESSIONS:]
    box_high = max(float(bar.high) for bar in box_bars)
    box_low = min(float(bar.low) for bar in box_bars)
    if box_high <= 0.0 or box_low <= 0.0:
        return None

    box_width = (box_high - box_low) / box_high
    if box_width > _MAX_BOX_WIDTH_PCT:
        return None
    if close <= box_high:
        return None

    raw_stop = (
        max(box_low, close - 0.9 * ctx.adr_points)
        if ctx.adr_points > 0.0
        else box_low
    )
    stop = round(raw_stop, 2) if raw_stop < close else None
    target = round(close + 2.5 * (close - stop), 2) if stop is not None else None

    return StrategySignal(
        side_bias="BUY",
        trade_type="SWING",
        strategy_name="Darvas Box",
        suggested_stop=stop,
        suggested_target=target,
        reasons=[
            f"Within 5% of 52W high ({close:.2f} >= 95% of {ctx.high_52w:.2f})",
            f"3-session Darvas Box [{box_low:.2f}, {box_high:.2f}] (width {box_width * 100:.1f}%)",
            f"Breakout close above box ceiling ({close:.2f} > {box_high:.2f}) on {ctx.volume_ratio:.2f}x volume",
        ],
    )
