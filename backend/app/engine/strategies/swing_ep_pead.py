"""Swing Episodic Pivot (EP / PEAD) momentum gap evaluator."""

from __future__ import annotations

from datetime import time

from . import StrategyContext, StrategySignal, prior_bars_high

_MIN_GAP_PCT = 5.0
_MAX_GAP_PCT = 19.0
_MIN_RVOL = 2.0
_EARLY_WINDOW_END = time(10, 30)
_EARLY_ADV_SHARE = 0.5


def _has_institutional_volume(ctx: StrategyContext) -> tuple[bool, str]:
    """Return True and audit description when RVOL or early opening volume qualifies."""
    if ctx.rvol >= _MIN_RVOL:
        return True, f"RVOL {ctx.rvol:.2f}x >= {_MIN_RVOL:.1f}x"
    if (
        ctx.now_t <= _EARLY_WINDOW_END
        and ctx.avg_daily_volume_20 > 0
        and ctx.latest_volume >= ctx.avg_daily_volume_20 * _EARLY_ADV_SHARE
    ):
        pct_adv = ctx.latest_volume / ctx.avg_daily_volume_20 * 100.0
        return True, f"Early volume {pct_adv:.1f}% of 20D ADV >= 50%"
    return False, ""


def evaluate_swing_ep_pead(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate Episodic Pivot / PEAD earnings-or-catalyst gap breakout."""
    close = ctx.close_price
    if close <= 0.0:
        return None
    if not (_MIN_GAP_PCT <= ctx.gap_pct < _MAX_GAP_PCT):
        return None
    if close <= ctx.open_price or close <= ctx.vwap:
        return None

    vol_ok, vol_reason = _has_institutional_volume(ctx)
    if not vol_ok:
        return None

    prior_high = prior_bars_high(ctx, lookback=5)
    breaks_orh = ctx.orh is not None and ctx.orh > 0.0 and close > ctx.orh
    breaks_5bar = prior_high is not None and close > prior_high
    if not (breaks_orh or breaks_5bar):
        return None

    breakout_reason = (
        f"Breakout above ORH ({ctx.orh:.2f})"
        if breaks_orh and ctx.orh is not None
        else f"Breakout above prior 5-bar high ({prior_high:.2f})"
    )

    stop: float | None = None
    if ctx.orl is not None and 0.0 < ctx.orl < close:
        stop = round(ctx.orl, 2)
    elif 0.0 < ctx.low_price < close:
        stop = round(ctx.low_price, 2)
    elif ctx.atr_14 > 0.0:
        stop = round(close - 1.5 * ctx.atr_14, 2)

    target = round(close + 2.5 * (close - stop), 2) if stop is not None and close > stop else None

    return StrategySignal(
        side_bias="BUY",
        trade_type="SWING",
        strategy_name="Episodic Pivot",
        is_episodic_pivot=True,
        suggested_stop=stop,
        suggested_target=target,
        reasons=[
            f"Episodic Pivot gap +{ctx.gap_pct:.2f}% (< 19% circuit cap)",
            vol_reason,
            f"Bullish close above VWAP ({close:.2f} > {ctx.vwap:.2f})",
            breakout_reason,
        ],
    )
