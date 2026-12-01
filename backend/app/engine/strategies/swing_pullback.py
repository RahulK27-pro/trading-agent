"""Swing pullback evaluators: 20/50 DMA Institutional Pullback & Connors/Bollinger Mean Reversion."""

from __future__ import annotations

from datetime import time

from . import StrategyContext, StrategySignal

_CLOSE_WINDOW_START = time(15, 0)
_CLOSE_WINDOW_END = time(15, 15)
_PULLBACK_MIN_VOL_RATIO = 1.3
_PULLBACK_MIN_RSI14 = 40.0
_CONNORS_MAX_RSI2 = 10.0
_ZSCORE_THRESHOLD = -2.0
_MAX_MEAN_REV_ADX = 20.0


def _is_near_ma(close: float, low: float, ma_level: float) -> bool:
    """Return True when price pulls back within 3% of `ma_level` or wicks within 1.5%."""
    if ma_level <= 0.0:
        return False
    if abs(close - ma_level) / ma_level <= 0.03:
        return True
    return low > 0.0 and low <= ma_level * 1.015 and close >= ma_level * 0.98


def _compute_daily_zscore(ctx: StrategyContext, window: int = 20) -> float | None:
    """Compute 20-bar daily close Z-Score for `ctx.close_price`, or None if insufficient bars."""
    if len(ctx.daily_candles) < window:
        return None
    closes = [float(bar.close) for bar in ctx.daily_candles[-window:]]
    mean = sum(closes) / window
    variance = sum((val - mean) ** 2 for val in closes) / window
    std = variance**0.5
    if std <= 0.0:
        return None
    return (ctx.close_price - mean) / std


def _evaluate_dma_pullback(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate 20/50 DMA institutional trend pullback."""
    close = ctx.close_price
    if not (ctx.sma_50 > ctx.sma_200 > 0.0 and close > ctx.sma_50):
        return None
    if close <= ctx.open_price:
        return None
    if ctx.volume_ratio < _PULLBACK_MIN_VOL_RATIO or ctx.rsi_14 <= _PULLBACK_MIN_RSI14:
        return None

    near_ema20 = _is_near_ma(close, ctx.low_price, ctx.ema_20)
    near_sma50 = _is_near_ma(close, ctx.low_price, ctx.sma_50)
    if not (near_ema20 or near_sma50):
        return None

    anchor = (
        f"20 EMA ({ctx.ema_20:.2f})" if near_ema20 else f"50 SMA ({ctx.sma_50:.2f})"
    )
    stop: float | None = None
    if 0.0 < ctx.low_price < close:
        stop = round(ctx.low_price, 2)
    elif ctx.atr_14 > 0.0:
        stop = round(close - 1.5 * ctx.atr_14, 2)
    target = round(close + 2.5 * (close - stop), 2) if stop is not None and close > stop else None

    return StrategySignal(
        side_bias="BUY",
        trade_type="SWING",
        strategy_name="20/50 DMA Pullback",
        suggested_stop=stop,
        suggested_target=target,
        reasons=[
            f"Stage-2 trend leader (Close {close:.2f} > 50 SMA {ctx.sma_50:.2f} > 200 SMA {ctx.sma_200:.2f})",
            f"Institutional pullback bounce near {anchor}",
            f"Green reversal close on {ctx.volume_ratio:.2f}x volume (RSI14 {ctx.rsi_14:.1f})",
        ],
    )


def _evaluate_connors_or_zscore(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate feature-flagged Connors RSI-2 and Bollinger Z-Score mean reversion."""
    connors_enabled = bool(ctx.feature_flags.get("CONNORS_RSI2", False))
    zscore_enabled = bool(ctx.feature_flags.get("BOLLINGER_ZSCORE", False))
    if not (connors_enabled or zscore_enabled):
        return None

    if not (_CLOSE_WINDOW_START <= ctx.now_t <= _CLOSE_WINDOW_END):
        return None

    close = ctx.close_price
    if not (close > ctx.sma_200 > 0.0):
        return None
    if ctx.adx_14_daily is not None and ctx.adx_14_daily >= _MAX_MEAN_REV_ADX:
        return None
    if close <= ctx.open_price:
        return None

    rsi2_hit = connors_enabled and ctx.rsi_2 < _CONNORS_MAX_RSI2
    z_score = _compute_daily_zscore(ctx) if zscore_enabled else None
    zscore_hit = zscore_enabled and z_score is not None and z_score <= _ZSCORE_THRESHOLD

    if not (rsi2_hit or zscore_hit):
        return None

    stop: float | None = None
    if ctx.atr_14 > 0.0:
        stop = round(close - 2.0 * ctx.atr_14, 2)
    elif 0.0 < ctx.low_price < close:
        stop = round(ctx.low_price, 2)

    target: float | None = None
    if ctx.sma_5 > close:
        target = round(ctx.sma_5, 2)
    elif ctx.sma_20 > close:
        target = round(ctx.sma_20, 2)

    reasons = [f"Close above 200 SMA ({close:.2f} > {ctx.sma_200:.2f})"]
    if rsi2_hit:
        reasons.append(f"Connors RSI(2)={ctx.rsi_2:.2f} < {_CONNORS_MAX_RSI2:.0f}")
    if zscore_hit and z_score is not None:
        reasons.append(f"20D Bollinger Z-Score={z_score:.2f} <= {_ZSCORE_THRESHOLD:.1f}")
    if ctx.adx_14_daily is not None:
        reasons.append(f"Daily ADX {ctx.adx_14_daily:.1f} < {_MAX_MEAN_REV_ADX:.0f}")
    reasons.append(f"Daily-close green reversal ({close:.2f} > {ctx.open_price:.2f})")

    strategy_name = "Connors RSI-2" if rsi2_hit else "Bollinger Z-Score"
    return StrategySignal(
        side_bias="BUY",
        trade_type="SWING",
        strategy_name=strategy_name,
        suggested_stop=stop,
        suggested_target=target,
        reasons=reasons,
    )


def evaluate_swing_pullback(ctx: StrategyContext) -> StrategySignal | None:
    """Evaluate swing pullback setups: 20/50 DMA Pullback first, then gated mean-reversion."""
    signal = _evaluate_dma_pullback(ctx)
    if signal is not None:
        return signal
    return _evaluate_connors_or_zscore(ctx)
