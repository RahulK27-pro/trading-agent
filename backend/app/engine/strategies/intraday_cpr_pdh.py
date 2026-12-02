"""Intraday CPR (Virgin CPR, Narrow CPR) and PDH/PDL level-interaction evaluators."""

from __future__ import annotations

from datetime import time

from . import StrategyContext, StrategySignal

_SESSION_START = time(9, 30)
_NARROW_CPR_END = time(11, 30)
_VIRGIN_CPR_END = time(14, 0)
_PDH_PDL_END = time(14, 30)
_MIN_BREAKOUT_VOL_RATIO = 1.5
_MIN_LEVEL_VOL_RATIO = 0.9
_TOUCH_TOLERANCE = 0.002


def _build_rr_target(
    side_bias: str, close: float, stop: float | None, rr: float = 2.0
) -> float | None:
    """Compute a symmetric risk-reward target when a valid stop exists."""
    if stop is None:
        return None
    if side_bias == "BUY" and close > stop:
        return round(close + rr * (close - stop), 2)
    if side_bias == "SELL" and stop > close:
        return round(close - rr * (stop - close), 2)
    return None


def _evaluate_virgin_cpr(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate Virgin CPR first-touch reversal (09:30-14:00)."""
    if not (_SESSION_START <= ctx.now_t <= _VIRGIN_CPR_END) or not ctx.virgin_cprs:
        return None
    if ctx.volume_ratio < _MIN_LEVEL_VOL_RATIO:
        return None

    close = ctx.close_price
    for raw_bc, raw_tc in ctx.virgin_cprs:
        bc, tc = min(raw_bc, raw_tc), max(raw_bc, raw_tc)
        if bc <= 0.0 or tc <= 0.0:
            continue
        if (raw_bc, raw_tc) in ctx.consumed_virgin_cprs or (bc, tc) in ctx.consumed_virgin_cprs:
            continue

        if (
            0.0 < ctx.low_price <= tc * (1.0 + _TOUCH_TOLERANCE)
            and close > tc
            and close > ctx.open_price
        ):
            stop = round(ctx.low_price, 2)
            return StrategySignal(
                side_bias="BUY",
                trade_type="INTRADAY",
                strategy_name="Virgin CPR Reversal",
                suggested_stop=stop,
                suggested_target=_build_rr_target("BUY", close, stop),
                reasons=[
                    f"Virgin CPR support bounce off [{bc:.2f}, {tc:.2f}]",
                    f"Bullish rejection close above TC ({close:.2f} > {tc:.2f})",
                ],
            )

        if (
            ctx.high_price >= bc * (1.0 - _TOUCH_TOLERANCE)
            and ctx.high_price > 0.0
            and close < bc
            and close < ctx.open_price
        ):
            stop = round(ctx.high_price, 2)
            return StrategySignal(
                side_bias="SELL",
                trade_type="INTRADAY",
                strategy_name="Virgin CPR Reversal",
                suggested_stop=stop,
                suggested_target=_build_rr_target("SELL", close, stop),
                reasons=[
                    f"Virgin CPR resistance rejection at [{bc:.2f}, {tc:.2f}]",
                    f"Bearish rejection close below BC ({close:.2f} < {bc:.2f})",
                ],
            )

    return None


def _evaluate_narrow_cpr_breakout(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate Narrow CPR breakout with VWAP confluence (09:30-11:30)."""
    if not (_SESSION_START <= ctx.now_t <= _NARROW_CPR_END):
        return None
    if not ctx.is_narrow_cpr or ctx.is_wide_cpr:
        return None
    if ctx.cpr_tc is None or ctx.cpr_bc is None or ctx.cpr_tc <= 0.0 or ctx.cpr_bc <= 0.0:
        return None
    if ctx.volume_ratio < _MIN_BREAKOUT_VOL_RATIO or ctx.vwap <= 0.0:
        return None

    bc, tc = min(ctx.cpr_bc, ctx.cpr_tc), max(ctx.cpr_bc, ctx.cpr_tc)
    close = ctx.close_price

    if close > tc and close > ctx.vwap and close > ctx.open_price:
        stop = round(max(bc, ctx.low_price), 2) if 0.0 < ctx.low_price < close else round(bc, 2)
        return StrategySignal(
            side_bias="BUY",
            trade_type="INTRADAY",
            strategy_name="Narrow CPR Breakout",
            suggested_stop=stop,
            suggested_target=_build_rr_target("BUY", close, stop),
            reasons=[
                f"Narrow CPR expansion above TC ({close:.2f} > {tc:.2f})",
                f"VWAP confluence ({close:.2f} > {ctx.vwap:.2f})",
                f"Volume surge {ctx.volume_ratio:.2f}x",
            ],
        )

    if close < bc and close < ctx.vwap and close < ctx.open_price:
        stop = round(min(tc, ctx.high_price), 2) if ctx.high_price > close else round(tc, 2)
        return StrategySignal(
            side_bias="SELL",
            trade_type="INTRADAY",
            strategy_name="Narrow CPR Breakout",
            suggested_stop=stop,
            suggested_target=_build_rr_target("SELL", close, stop),
            reasons=[
                f"Narrow CPR breakdown below BC ({close:.2f} < {bc:.2f})",
                f"VWAP confluence ({close:.2f} < {ctx.vwap:.2f})",
                f"Volume surge {ctx.volume_ratio:.2f}x",
            ],
        )

    return None


def _sweep_target(ctx: StrategyContext, side_bias: str) -> float | None:
    """Return Pivot or VWAP mean-reversion target for a PDH/PDL liquidity sweep."""
    close = ctx.close_price
    candidates = [ctx.cpr_pivot, ctx.vwap if ctx.vwap > 0.0 else None]
    for level in candidates:
        if level is None or level <= 0.0:
            continue
        if side_bias == "SELL" and level < close:
            return round(level, 2)
        if side_bias == "BUY" and level > close:
            return round(level, 2)
    return None


def _sweep_extreme(ctx: StrategyContext, level: float, side_bias: str) -> float | None:
    """Return 1-bar or 2-bar liquidity-sweep extreme beyond `level`, or None if unpierced."""
    prev_bar = ctx.candles_1m[-2] if len(ctx.candles_1m) >= 2 else None
    if side_bias == "SELL":
        curr_pierced = ctx.high_price > level
        prev_pierced = prev_bar is not None and float(prev_bar.high) > level
        if not (curr_pierced or prev_pierced):
            return None
        candidates = [
            v
            for v in (
                ctx.high_price if curr_pierced else 0.0,
                float(prev_bar.high) if prev_pierced and prev_bar is not None else 0.0,
            )
            if v > 0.0
        ]
        return max(candidates) if candidates else None

    curr_pierced = 0.0 < ctx.low_price < level
    prev_pierced = prev_bar is not None and 0.0 < float(prev_bar.low) < level
    if not (curr_pierced or prev_pierced):
        return None
    candidates = [
        v
        for v in (
            ctx.low_price if curr_pierced else 0.0,
            float(prev_bar.low) if prev_pierced and prev_bar is not None else 0.0,
        )
        if v > 0.0
    ]
    return min(candidates) if candidates else None


def _evaluate_pdh_pdl(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate PDH/PDL breakout-retest holds and 1-2 bar liquidity-sweep reversals (09:30-14:30)."""
    if not (_SESSION_START <= ctx.now_t <= _PDH_PDL_END):
        return None
    if ctx.volume_ratio < _MIN_LEVEL_VOL_RATIO:
        return None

    close = ctx.close_price

    # 1. Breakout-Retest Hold (requires VWAP alignment)
    if ctx.vwap > 0.0:
        if (
            ctx.pdh is not None
            and ctx.pdh > 0.0
            and 0.0 < ctx.low_price <= ctx.pdh * (1.0 + _TOUCH_TOLERANCE)
            and close > ctx.pdh
            and close > ctx.vwap
            and close > ctx.open_price
        ):
            stop = round(ctx.low_price, 2)
            return StrategySignal(
                side_bias="BUY",
                trade_type="INTRADAY",
                strategy_name="PDH Breakout-Retest",
                suggested_stop=stop,
                suggested_target=_build_rr_target("BUY", close, stop),
                reasons=[
                    f"PDH retest hold ({ctx.low_price:.2f} tested {ctx.pdh:.2f}, closed {close:.2f})",
                    f"Above VWAP ({close:.2f} > {ctx.vwap:.2f})",
                ],
            )

        if (
            ctx.pdl is not None
            and ctx.pdl > 0.0
            and ctx.high_price >= ctx.pdl * (1.0 - _TOUCH_TOLERANCE)
            and ctx.high_price > 0.0
            and close < ctx.pdl
            and close < ctx.vwap
            and close < ctx.open_price
        ):
            stop = round(ctx.high_price, 2)
            return StrategySignal(
                side_bias="SELL",
                trade_type="INTRADAY",
                strategy_name="PDL Breakdown-Retest",
                suggested_stop=stop,
                suggested_target=_build_rr_target("SELL", close, stop),
                reasons=[
                    f"PDL retest rejection ({ctx.high_price:.2f} tested {ctx.pdl:.2f}, closed {close:.2f})",
                    f"Below VWAP ({close:.2f} < {ctx.vwap:.2f})",
                ],
            )

    # 2. Liquidity-Sweep Reversal (1-bar or 2-bar sweep & reclaim inside level)
    if ctx.pdh is not None and ctx.pdh > 0.0 and close < ctx.pdh and close < ctx.open_price:
        sweep_high = _sweep_extreme(ctx, ctx.pdh, "SELL")
        if sweep_high is not None:
            stop = round(sweep_high, 2)
            target = _sweep_target(ctx, "SELL") or _build_rr_target("SELL", close, stop)
            return StrategySignal(
                side_bias="SELL",
                trade_type="INTRADAY",
                strategy_name="PDH Liquidity-Sweep Reversal",
                suggested_stop=stop,
                suggested_target=target,
                reasons=[
                    f"PDH liquidity sweep ({sweep_high:.2f} > {ctx.pdh:.2f}) failed back below",
                    f"Bearish rejection close ({close:.2f} < {ctx.open_price:.2f})",
                ],
            )

    if ctx.pdl is not None and ctx.pdl > 0.0 and close > ctx.pdl and close > ctx.open_price:
        sweep_low = _sweep_extreme(ctx, ctx.pdl, "BUY")
        if sweep_low is not None:
            stop = round(sweep_low, 2)
            target = _sweep_target(ctx, "BUY") or _build_rr_target("BUY", close, stop)
            return StrategySignal(
                side_bias="BUY",
                trade_type="INTRADAY",
                strategy_name="PDL Liquidity-Sweep Reversal",
                suggested_stop=stop,
                suggested_target=target,
                reasons=[
                    f"PDL liquidity sweep ({sweep_low:.2f} < {ctx.pdl:.2f}) reclaimed above",
                    f"Bullish rejection close ({close:.2f} > {ctx.open_price:.2f})",
                ],
            )

    return None


def evaluate_intraday_cpr_pdh(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate intraday CPR and PDH/PDL structural setups."""
    for evaluator in (
        _evaluate_virgin_cpr,
        _evaluate_narrow_cpr_breakout,
        _evaluate_pdh_pdl,
    ):
        signal = evaluator(ctx)
        if signal is not None:
            return signal
    return None
