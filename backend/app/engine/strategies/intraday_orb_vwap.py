"""Intraday Gap-and-Go, 15m ORB, VWAP/Weekly-AVWAP Pullback, and VWAP 2SD Exhaustion evaluators."""

from __future__ import annotations

from datetime import time

from . import StrategyContext, StrategySignal, to_ist_date

_GAP_START = time(9, 25)
_GAP_RESERVED_END = time(9, 30)
_GAP_END = time(10, 15)
_ORB_START = time(9, 30)
_ORB_END = time(10, 30)
_VWAP_MORNING_START = time(10, 0)
_VWAP_MORNING_END = time(12, 0)
_VWAP_AFTERNOON_START = time(14, 0)
_VWAP_AFTERNOON_END = time(14, 30)
_FADE_START = time(10, 0)
_FADE_END = time(14, 0)

_MIN_GAP_PCT = 1.5
_MAX_GAP_PCT = 5.0
_MIN_GAP_VOL_RATIO = 0.9
_MIN_ORB_VOL_RATIO = 1.5
_MIN_ORB_RVOL = 2.0
_MIN_VWAP_PULLBACK_VOL_RATIO = 0.8
_PULLBACK_LOOKBACK_BARS = 3
_PULLBACK_TOLERANCE = 0.003
_COUNTER_TREND_VOL_RATIO = 1.1
_COUNTER_TREND_RVOL = 2.2
_COUNTER_TREND_GAP_PCT = 1.0
_MAX_FADE_ADX = 25.0
_MAX_FLAT_VWAP_SLOPE = 0.002
_MIN_FADE_DIST = 0.012
_MIN_WICK_RATIO = 0.35


def _prior_session_extremes(ctx: StrategyContext) -> tuple[float | None, float | None]:
    """Return prior intraday high/low (or PDH/PDL fallback) for Gap-and-Go breakout checks."""
    candles = ctx.candles_1m or ctx.candles_5m
    if len(candles) >= 2:
        session_prior = [
            bar for bar in candles[:-1] if to_ist_date(bar.timestamp) == ctx.session_date
        ]
        ref_bars = session_prior if session_prior else candles[-6:-1]
        if ref_bars:
            return (
                max(float(bar.high) for bar in ref_bars),
                min(float(bar.low) for bar in ref_bars),
            )
    high = ctx.pdh if ctx.pdh is not None and ctx.pdh > 0.0 else None
    low = ctx.pdl if ctx.pdl is not None and ctx.pdl > 0.0 else None
    return high, low


def _evaluate_gap_and_go(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate Gap-and-Go opening momentum (09:25-10:15)."""
    if not (_GAP_START <= ctx.now_t <= _GAP_END):
        return None
    if not (_MIN_GAP_PCT <= abs(ctx.gap_pct) <= _MAX_GAP_PCT):
        return None
    if ctx.vwap <= 0.0:
        return None
    if ctx.volume_ma_20 > 0.0 and ctx.volume_ratio < _MIN_GAP_VOL_RATIO:
        return None

    recent_high, recent_low = _prior_session_extremes(ctx)
    close = ctx.close_price

    if (
        ctx.gap_pct >= _MIN_GAP_PCT
        and close > ctx.vwap
        and close > ctx.open_price
        and recent_high is not None
        and close > recent_high
    ):
        stop = round(ctx.vwap, 2) if ctx.vwap < close else None
        target = round(close + 2.0 * (close - stop), 2) if stop is not None else None
        return StrategySignal(
            side_bias="BUY",
            trade_type="INTRADAY",
            strategy_name="Gap-and-Go",
            suggested_stop=stop,
            suggested_target=target,
            reasons=[
                f"Gap-and-Go +{ctx.gap_pct:.2f}% holding above VWAP ({ctx.vwap:.2f})",
                f"Breaking prior high ({recent_high:.2f})",
                f"Volume ratio {ctx.volume_ratio:.2f}x",
            ],
        )

    if (
        ctx.gap_pct <= -_MIN_GAP_PCT
        and close < ctx.vwap
        and close < ctx.open_price
        and recent_low is not None
        and close < recent_low
    ):
        stop = round(ctx.vwap, 2) if ctx.vwap > close else None
        target = round(close - 2.0 * (stop - close), 2) if stop is not None else None
        return StrategySignal(
            side_bias="SELL",
            trade_type="INTRADAY",
            strategy_name="Gap-and-Go",
            suggested_stop=stop,
            suggested_target=target,
            reasons=[
                f"Gap-and-Go {ctx.gap_pct:.2f}% holding below VWAP ({ctx.vwap:.2f})",
                f"Breaking prior low ({recent_low:.2f})",
                f"Volume ratio {ctx.volume_ratio:.2f}x",
            ],
        )

    return None


def _evaluate_orb(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate 15-minute Opening Range Breakout + RVOL >= 2.0 (09:30-10:30)."""
    if not (_ORB_START <= ctx.now_t <= _ORB_END):
        return None
    if ctx.orh is None or ctx.orl is None or ctx.orh <= 0.0 or ctx.orl <= 0.0:
        return None
    if ctx.volume_ratio < _MIN_ORB_VOL_RATIO or ctx.rvol < _MIN_ORB_RVOL or ctx.vwap <= 0.0:
        return None

    close = ctx.close_price
    if (
        close > ctx.orh
        and close > ctx.vwap
        and close > ctx.open_price
        and 45.0 <= ctx.rsi_14 <= 80.0
    ):
        stop = round(max(ctx.orl, ctx.vwap), 2) if max(ctx.orl, ctx.vwap) < close else round(ctx.orl, 2)
        target = round(close + 2.0 * (close - stop), 2) if close > stop else None
        return StrategySignal(
            side_bias="BUY",
            trade_type="INTRADAY",
            strategy_name="ORB",
            suggested_stop=stop,
            suggested_target=target,
            reasons=[
                f"15m ORB upside breakout ({close:.2f} > ORH {ctx.orh:.2f})",
                f"Above VWAP ({ctx.vwap:.2f}) with RSI14 {ctx.rsi_14:.1f}",
                f"RVOL {ctx.rvol:.2f}x & volume {ctx.volume_ratio:.2f}x",
            ],
        )

    if (
        close < ctx.orl
        and close < ctx.vwap
        and close < ctx.open_price
        and 20.0 <= ctx.rsi_14 <= 55.0
    ):
        stop = round(min(ctx.orh, ctx.vwap), 2) if min(ctx.orh, ctx.vwap) > close else round(ctx.orh, 2)
        target = round(close - 2.0 * (stop - close), 2) if stop > close else None
        return StrategySignal(
            side_bias="SELL",
            trade_type="INTRADAY",
            strategy_name="ORB",
            suggested_stop=stop,
            suggested_target=target,
            reasons=[
                f"15m ORB downside breakdown ({close:.2f} < ORL {ctx.orl:.2f})",
                f"Below VWAP ({ctx.vwap:.2f}) with RSI14 {ctx.rsi_14:.1f}",
                f"RVOL {ctx.rvol:.2f}x & volume {ctx.volume_ratio:.2f}x",
            ],
        )

    return None


def _touched_anchor_recently(
    ctx: StrategyContext, anchors: list[float], side_bias: str
) -> bool:
    """Return True when the last 3 bars (or current bar) pulled back within 0.3% of any anchor."""
    candles = ctx.candles_5m or ctx.candles_1m
    recent = candles[-_PULLBACK_LOOKBACK_BARS:] if candles else []
    for anchor in anchors:
        if recent:
            if side_bias == "BUY" and any(
                float(bar.low) <= anchor * (1.0 + _PULLBACK_TOLERANCE) for bar in recent
            ):
                return True
            if side_bias == "SELL" and any(
                float(bar.high) >= anchor * (1.0 - _PULLBACK_TOLERANCE) for bar in recent
            ):
                return True
        else:
            if side_bias == "BUY" and 0.0 < ctx.low_price <= anchor * (1.0 + _PULLBACK_TOLERANCE):
                return True
            if side_bias == "SELL" and ctx.high_price >= anchor * (1.0 - _PULLBACK_TOLERANCE):
                return True
    return False


def _resolved_pullback_emas(ctx: StrategyContext) -> tuple[float, float, str]:
    """Use 5m EMAs when populated, falling back to 1m EMAs for backward compatibility."""
    if ctx.ema_9_5m > 0.0 and ctx.ema_21_5m > 0.0:
        return ctx.ema_9_5m, ctx.ema_21_5m, "5m"
    return ctx.ema_9, ctx.ema_21, "1m"


def _passes_nifty_counter_trend_guard(ctx: StrategyContext, side_bias: str) -> bool:
    """Require strong relative strength/weakness + volume when trading counter to Nifty 20/50 EMA."""
    if side_bias == "SELL" and ctx.nifty_above_20_ema and ctx.nifty_above_50_ema:
        has_weakness = ctx.gap_pct <= -_COUNTER_TREND_GAP_PCT or ctx.rvol >= _COUNTER_TREND_RVOL
        return has_weakness and ctx.volume_ratio >= _COUNTER_TREND_VOL_RATIO
    if side_bias == "BUY" and (not ctx.nifty_above_20_ema) and (not ctx.nifty_above_50_ema):
        has_strength = ctx.gap_pct >= _COUNTER_TREND_GAP_PCT or ctx.rvol >= _COUNTER_TREND_RVOL
        return has_strength and ctx.volume_ratio >= _COUNTER_TREND_VOL_RATIO
    return True


def _evaluate_vwap_pullback(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate Institutional VWAP / Weekly AVWAP trend pullback (10:00-12:00 or 14:00-14:30)."""
    in_window = (_VWAP_MORNING_START <= ctx.now_t <= _VWAP_MORNING_END) or (
        _VWAP_AFTERNOON_START <= ctx.now_t <= _VWAP_AFTERNOON_END
    )
    if not in_window or ctx.vwap <= 0.0:
        return None
    if ctx.volume_ratio < _MIN_VWAP_PULLBACK_VOL_RATIO:
        return None

    anchors = [ctx.vwap]
    has_weekly = ctx.weekly_avwap is not None and ctx.weekly_avwap > 0.0
    if has_weekly and ctx.weekly_avwap is not None:
        anchors.append(ctx.weekly_avwap)

    ema_fast, ema_slow, ema_tf = _resolved_pullback_emas(ctx)
    close = ctx.close_price
    if (
        ema_fast > ema_slow
        and close > ctx.vwap
        and (not has_weekly or (ctx.weekly_avwap is not None and close > ctx.weekly_avwap))
        and close > ctx.open_price
        and _passes_nifty_counter_trend_guard(ctx, "BUY")
        and _touched_anchor_recently(ctx, anchors, "BUY")
    ):
        stop = round(ctx.low_price, 2) if 0.0 < ctx.low_price < close else round(ctx.vwap, 2)
        target = round(close + 2.0 * (close - stop), 2) if close > stop else None
        return StrategySignal(
            side_bias="BUY",
            trade_type="INTRADAY",
            strategy_name="Institutional VWAP Pullback",
            suggested_stop=stop,
            suggested_target=target,
            reasons=[
                f"Uptrend {ema_tf} EMA9 > EMA21 ({ema_fast:.2f} > {ema_slow:.2f})",
                f"Bullish rejection off VWAP ({ctx.vwap:.2f}) on {ctx.volume_ratio:.2f}x vol",
            ],
        )

    if (
        ema_fast < ema_slow
        and close < ctx.vwap
        and (not has_weekly or (ctx.weekly_avwap is not None and close < ctx.weekly_avwap))
        and close < ctx.open_price
        and _passes_nifty_counter_trend_guard(ctx, "SELL")
        and _touched_anchor_recently(ctx, anchors, "SELL")
    ):
        stop = round(ctx.high_price, 2) if ctx.high_price > close else round(ctx.vwap, 2)
        target = round(close - 2.0 * (stop - close), 2) if stop > close else None
        return StrategySignal(
            side_bias="SELL",
            trade_type="INTRADAY",
            strategy_name="Institutional VWAP Pullback",
            suggested_stop=stop,
            suggested_target=target,
            reasons=[
                f"Downtrend {ema_tf} EMA9 < EMA21 ({ema_fast:.2f} < {ema_slow:.2f})",
                f"Bearish rejection off VWAP ({ctx.vwap:.2f}) on {ctx.volume_ratio:.2f}x vol",
            ],
        )

    return None


def _evaluate_vwap_2sd_fade(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate strictly gated VWAP +/-2SD exhaustion reversal (10:00-14:00)."""
    if not ctx.feature_flags.get("VWAP_2SD_FADE", False):
        return None
    if not (_FADE_START <= ctx.now_t <= _FADE_END):
        return None
    if not ctx.is_wide_cpr:
        return None
    if ctx.adx_14_5m is not None and ctx.adx_14_5m >= _MAX_FADE_ADX:
        return None
    if abs(ctx.vwap_slope) > _MAX_FLAT_VWAP_SLOPE:
        return None
    if ctx.vwap <= 0.0 or abs(ctx.close_price - ctx.vwap) / ctx.vwap < _MIN_FADE_DIST:
        return None
    if ctx.latest_volume >= ctx.prior_volume:
        return None

    bar_range = ctx.high_price - ctx.low_price
    if bar_range <= 0.0:
        return None

    close = ctx.close_price
    upper_wick = ctx.high_price - max(ctx.open_price, close)
    lower_wick = min(ctx.open_price, close) - ctx.low_price

    if (
        close > ctx.vwap
        and ctx.rsi_14 > 78.0
        and close < ctx.open_price
        and (upper_wick / bar_range) >= _MIN_WICK_RATIO
        and (ctx.vwap_upper_2sd is None or ctx.vwap_upper_2sd <= 0.0 or close <= ctx.vwap_upper_2sd)
    ):
        return StrategySignal(
            side_bias="SELL",
            trade_type="INTRADAY",
            strategy_name="VWAP 2SD Exhaustion Reversal",
            suggested_stop=round(ctx.high_price, 2),
            suggested_target=round(ctx.vwap, 2),
            reasons=[
                f"Wide CPR + flat VWAP slope ({ctx.vwap_slope:.4f}) exhaustion fade",
                f"Overbought RSI14 {ctx.rsi_14:.1f} > 78 with {upper_wick / bar_range * 100:.0f}% upper wick",
                f"Declining volume ({ctx.latest_volume} < {ctx.prior_volume}) back inside upper 2SD",
            ],
        )

    if (
        close < ctx.vwap
        and ctx.rsi_14 < 22.0
        and close > ctx.open_price
        and (lower_wick / bar_range) >= _MIN_WICK_RATIO
        and (ctx.vwap_lower_2sd is None or ctx.vwap_lower_2sd <= 0.0 or close >= ctx.vwap_lower_2sd)
    ):
        return StrategySignal(
            side_bias="BUY",
            trade_type="INTRADAY",
            strategy_name="VWAP 2SD Exhaustion Reversal",
            suggested_stop=round(ctx.low_price, 2),
            suggested_target=round(ctx.vwap, 2),
            reasons=[
                f"Wide CPR + flat VWAP slope ({ctx.vwap_slope:.4f}) exhaustion fade",
                f"Oversold RSI14 {ctx.rsi_14:.1f} < 22 with {lower_wick / bar_range * 100:.0f}% lower wick",
                f"Declining volume ({ctx.latest_volume} < {ctx.prior_volume}) back inside lower 2SD",
            ],
        )

    return None


def evaluate_intraday_orb_vwap(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate intraday Gap-and-Go, ORB, VWAP Pullback, and VWAP 2SD Exhaustion."""
    gap_signal = _evaluate_gap_and_go(ctx)
    if gap_signal is not None:
        return gap_signal

    if _GAP_START <= ctx.now_t < _GAP_RESERVED_END:
        return None

    for evaluator in (
        _evaluate_orb,
        _evaluate_vwap_pullback,
        _evaluate_vwap_2sd_fade,
    ):
        signal = evaluator(ctx)
        if signal is not None:
            return signal

    return None
