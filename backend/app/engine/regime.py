"""4-Tier Market-Regime Engine for Nifty 50, India VIX, and Nifty 200 breadth."""

from __future__ import annotations

from enum import IntEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

AllowedTradeMode = Literal["SWING", "INTRADAY", "CASH"]


class MarketRegime(IntEnum):
    """Four-tier market regime classification."""

    RISK_ON_BULL = 1
    NEUTRAL_ROTATIONAL = 2
    RISK_OFF_DISTRIBUTION = 3
    DEEP_RISK_OFF_PANIC = 4


class RegimeAssessment(BaseModel):
    """Deterministic market regime evaluation output."""

    regime: int
    label: str
    allowed_modes: list[AllowedTradeMode]
    size_throttle: float
    nifty_close: float
    nifty_ema_20: float
    nifty_ema_50: float
    nifty_ema_200: float
    india_vix: float | None = None
    breadth_50dma_pct: float | None = None
    breadth_200dma_pct: float | None = None
    reasons: list[str] = Field(default_factory=list)


def _extract_close(candle: Any) -> float | None:
    """Extract close price from a Candle model, mapping, or numeric value."""
    if isinstance(candle, (int, float)):
        val = float(candle)
        return val if val > 0 else None
    if isinstance(candle, dict):
        raw = candle.get("close")
    else:
        raw = getattr(candle, "close", None)
    if raw is None:
        return None
    try:
        val = float(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _daily_pct_above_sma(
    closes_list: list[list[float]],
    period: int,
    offset: int,
) -> float | None:
    """Compute percentage of stocks above `period`-day SMA at `offset` days from end."""
    eligible = 0
    above = 0
    min_len = period + offset
    for closes in closes_list:
        if len(closes) < min_len:
            continue
        idx = len(closes) - 1 - offset
        window = closes[idx - period + 1 : idx + 1]
        sma = sum(window) / period
        eligible += 1
        if closes[idx] > sma:
            above += 1
    if eligible == 0:
        return None
    return (above / eligible) * 100.0


def compute_smoothed_breadth(
    daily_candles_map: dict[str, list[Any]],
    window_days: int = 5,
) -> tuple[float | None, float | None]:
    """Compute N-day smoothed % of stocks above their 50-DMA and 200-DMA."""
    if not daily_candles_map:
        return None, None

    closes_list: list[list[float]] = []
    for candles in daily_candles_map.values():
        if not candles:
            continue
        parsed = [c for item in candles if (c := _extract_close(item)) is not None]
        if parsed:
            closes_list.append(parsed)

    if not closes_list:
        return None, None

    days = max(1, int(window_days))
    pct_50_samples: list[float] = []
    pct_200_samples: list[float] = []

    for offset in range(days):
        pct_50 = _daily_pct_above_sma(closes_list, 50, offset)
        if pct_50 is not None:
            pct_50_samples.append(pct_50)
        pct_200 = _daily_pct_above_sma(closes_list, 200, offset)
        if pct_200 is not None:
            pct_200_samples.append(pct_200)

    breadth_50 = round(sum(pct_50_samples) / len(pct_50_samples), 2) if pct_50_samples else None
    breadth_200 = round(sum(pct_200_samples) / len(pct_200_samples), 2) if pct_200_samples else None
    return breadth_50, breadth_200


def _collect_panic_reasons(
    *,
    nifty_close: float,
    nifty_ema_200: float,
    india_vix: float | None,
    breadth_50dma_pct: float | None,
) -> list[str]:
    """Return triggered Regime 4 (Deep Risk-Off / Panic) reasons."""
    reasons: list[str] = []
    if nifty_ema_200 > 0 and nifty_close < nifty_ema_200:
        reasons.append(f"Nifty close {nifty_close:.2f} < 200 EMA {nifty_ema_200:.2f}")
    if india_vix is not None and india_vix > 25.0:
        reasons.append(f"India VIX {india_vix:.2f} > 25.0")
    if breadth_50dma_pct is not None and breadth_50dma_pct < 20.0:
        reasons.append(f"50-DMA breadth {breadth_50dma_pct:.1f}% < 20.0%")
    return reasons


def _collect_risk_off_reasons(
    *,
    nifty_close: float,
    nifty_ema_50: float,
    india_vix: float | None,
    breadth_50dma_pct: float | None,
) -> list[str]:
    """Return triggered Regime 3 (Risk-Off / Distribution) reasons."""
    reasons: list[str] = []
    if nifty_ema_50 > 0 and nifty_close < nifty_ema_50:
        reasons.append(f"Nifty close {nifty_close:.2f} < 50 EMA {nifty_ema_50:.2f}")
    if india_vix is not None and 22.0 <= india_vix <= 25.0:
        reasons.append(f"India VIX {india_vix:.2f} in elevated 22.0–25.0 band")
    if breadth_50dma_pct is not None and 20.0 <= breadth_50dma_pct < 40.0:
        reasons.append(f"50-DMA breadth {breadth_50dma_pct:.1f}% in weak 20%–40% band")
    return reasons


def _check_bull_conditions(
    *,
    nifty_close: float,
    nifty_ema_20: float,
    nifty_ema_50: float,
    india_vix: float | None,
    breadth_50dma_pct: float | None,
    breadth_200dma_pct: float | None,
) -> tuple[bool, list[str]]:
    """Verify all Regime 1 (Risk-On Broad Bull) requirements and collect reasons."""
    blockers: list[str] = []
    if not (nifty_ema_20 > 0 and nifty_close > nifty_ema_20):
        blockers.append(f"Nifty close {nifty_close:.2f} not above 20 EMA {nifty_ema_20:.2f}")
    if not (nifty_ema_50 > 0 and nifty_close > nifty_ema_50):
        blockers.append(f"Nifty close {nifty_close:.2f} not above 50 EMA {nifty_ema_50:.2f}")
    if india_vix is not None and india_vix >= 15.0:
        blockers.append(f"India VIX {india_vix:.2f} >= 15.0")
    if breadth_50dma_pct is not None and breadth_50dma_pct < 60.0:
        blockers.append(f"50-DMA breadth {breadth_50dma_pct:.1f}% < 60.0%")
    if breadth_200dma_pct is not None and breadth_200dma_pct < 50.0:
        blockers.append(f"200-DMA breadth {breadth_200dma_pct:.1f}% < 50.0%")

    if blockers:
        return False, blockers

    confirmations = [
        f"Nifty close {nifty_close:.2f} > 20 EMA ({nifty_ema_20:.2f}) & 50 EMA ({nifty_ema_50:.2f})"
    ]
    if india_vix is not None:
        confirmations.append(f"India VIX {india_vix:.2f} < 15.0")
    if breadth_50dma_pct is not None:
        confirmations.append(f"50-DMA breadth {breadth_50dma_pct:.1f}% >= 60.0%")
    if breadth_200dma_pct is not None:
        confirmations.append(f"200-DMA breadth {breadth_200dma_pct:.1f}% >= 50.0%")
    return True, confirmations


def evaluate_market_regime(
    *,
    nifty_close: float,
    nifty_ema_20: float,
    nifty_ema_50: float,
    nifty_ema_200: float,
    india_vix: float | None = None,
    breadth_50dma_pct: float | None = None,
    breadth_200dma_pct: float | None = None,
) -> RegimeAssessment:
    """Evaluate 4-tier market regime from Nifty EMAs, India VIX, and breadth."""
    base_kwargs = {
        "nifty_close": nifty_close,
        "nifty_ema_20": nifty_ema_20,
        "nifty_ema_50": nifty_ema_50,
        "nifty_ema_200": nifty_ema_200,
        "india_vix": india_vix,
        "breadth_50dma_pct": breadth_50dma_pct,
        "breadth_200dma_pct": breadth_200dma_pct,
    }

    if nifty_close <= 0:
        return RegimeAssessment(
            regime=int(MarketRegime.RISK_OFF_DISTRIBUTION),
            label=MarketRegime.RISK_OFF_DISTRIBUTION.name,
            allowed_modes=["INTRADAY"],
            size_throttle=0.5,
            reasons=["Nifty 50 close <= 0 (unavailable); fail-safe Risk-Off (Intraday only)."],
            **base_kwargs,
        )

    panic_reasons = _collect_panic_reasons(
        nifty_close=nifty_close,
        nifty_ema_200=nifty_ema_200,
        india_vix=india_vix,
        breadth_50dma_pct=breadth_50dma_pct,
    )
    if panic_reasons:
        return RegimeAssessment(
            regime=int(MarketRegime.DEEP_RISK_OFF_PANIC),
            label=MarketRegime.DEEP_RISK_OFF_PANIC.name,
            allowed_modes=["CASH"],
            size_throttle=0.0,
            reasons=panic_reasons,
            **base_kwargs,
        )

    risk_off_reasons = _collect_risk_off_reasons(
        nifty_close=nifty_close,
        nifty_ema_50=nifty_ema_50,
        india_vix=india_vix,
        breadth_50dma_pct=breadth_50dma_pct,
    )
    if risk_off_reasons:
        return RegimeAssessment(
            regime=int(MarketRegime.RISK_OFF_DISTRIBUTION),
            label=MarketRegime.RISK_OFF_DISTRIBUTION.name,
            allowed_modes=["INTRADAY"],
            size_throttle=0.5,
            reasons=risk_off_reasons,
            **base_kwargs,
        )

    is_bull, bull_reasons = _check_bull_conditions(
        nifty_close=nifty_close,
        nifty_ema_20=nifty_ema_20,
        nifty_ema_50=nifty_ema_50,
        india_vix=india_vix,
        breadth_50dma_pct=breadth_50dma_pct,
        breadth_200dma_pct=breadth_200dma_pct,
    )
    if is_bull:
        return RegimeAssessment(
            regime=int(MarketRegime.RISK_ON_BULL),
            label=MarketRegime.RISK_ON_BULL.name,
            allowed_modes=["SWING", "INTRADAY"],
            size_throttle=1.0,
            reasons=bull_reasons,
            **base_kwargs,
        )

    return RegimeAssessment(
        regime=int(MarketRegime.NEUTRAL_ROTATIONAL),
        label=MarketRegime.NEUTRAL_ROTATIONAL.name,
        allowed_modes=["INTRADAY", "SWING"],
        size_throttle=0.75,
        reasons=bull_reasons or ["Neutral/rotational conditions; Intraday priority + 75% Swing size."],
        **base_kwargs,
    )
