"""Gate 1 (Intraday vs. Swing Classifier) and backwards-compatible Gate 3 re-exports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from math import floor
from typing import Optional

import pytz

from app.engine.anti_loss import AntiLossGuard, RiskConfig, TradeType

IST = pytz.timezone("Asia/Kolkata")


@dataclass
class MarketSnapshot:
    """Point-in-time market and stock metrics consumed by Gate 1 classifier."""

    symbol: str
    ltp: float
    adr_pct: float              # 20-day Average Daily Range (%)
    avg_daily_volume: int       # 20-day average volume
    rvol: float                 # Current intraday relative volume
    above_50_dma: bool
    above_200_dma: bool
    nifty_above_20_ema: bool
    nifty_above_50_ema: bool
    days_to_earnings: Optional[int]  # None if unknown/far away
    is_gap_and_go_candidate: bool = False  # 1.5%-5% news gap setup allowed at 09:25-09:30
    gap_pct: float = 0.0
    market_regime: int = 1
    allowed_modes: list[str] | None = None
    size_throttle: float = 1.0
    cpr_width_pct: float | None = None
    is_narrow_cpr: bool = False
    is_wide_cpr: bool = False
    is_catalyst_day: bool = False
    is_high_conviction_cnc: bool = False


@dataclass
class ClassificationResult:
    """Gate 1 output indicating SWING, INTRADAY, or IGNORE and max share capacity."""

    trade_type: TradeType
    reason: str
    max_qty: int = 0


class TradeClassifier:
    """Gate 1: Classifies a watchlist stock into SWING, INTRADAY, or IGNORE."""

    def __init__(self, config: RiskConfig = RiskConfig()) -> None:
        self.cfg = config

    def _now_ist(self) -> time:
        return datetime.now(IST).time()

    def _cnc_price_allowed(
        self, snap: MarketSnapshot, allocated_cnc_cap: float | None = None
    ) -> bool:
        """Check tier-specific CNC delivery price bounds."""
        if self.cfg.account_tier != "PHASE_1":
            return self.cfg.min_price <= snap.ltp <= self.cfg.max_price

        if self.cfg.cnc_min_price <= snap.ltp <= self.cfg.cnc_max_price:
            return True

        cap = (
            allocated_cnc_cap
            if allocated_cnc_cap is not None
            else AntiLossGuard(self.cfg).resolve_throttled_limits(
                TradeType.SWING, snap.size_throttle
            )[0]
        )
        return (
            self.cfg.cnc_max_price < snap.ltp <= self.cfg.cnc_high_conviction_max_price
            and (snap.is_high_conviction_cnc or snap.is_gap_and_go_candidate)
            and snap.ltp <= cap
        )

    def _swing_regime_allowed(self, snap: MarketSnapshot) -> bool:
        """Return True if macro market regime permits CNC Swing entries."""
        if snap.market_regime >= 3:
            return False
        if snap.allowed_modes is not None:
            return "SWING" in snap.allowed_modes
        return snap.nifty_above_20_ema and snap.nifty_above_50_ema

    def classify(
        self, snap: MarketSnapshot, current_time: Optional[time] = None
    ) -> ClassificationResult:
        """Classify candidate into SWING, INTRADAY, or IGNORE for the current IST time."""
        now = current_time or self._now_ist()

        # 0. Regime 4 Cash Preservation Override
        if snap.market_regime == 4 or (
            snap.allowed_modes is not None
            and "CASH" in snap.allowed_modes
            and len(snap.allowed_modes) == 1
        ):
            return ClassificationResult(
                TradeType.IGNORE,
                "Regime 4 Deep Risk-Off: 100% Cash Preservation",
            )

        # 1. Universal Universe & Liquidity Filter
        if not (self.cfg.min_price <= snap.ltp <= self.cfg.max_price):
            return ClassificationResult(
                TradeType.IGNORE,
                f"Price ₹{snap.ltp} outside ₹{self.cfg.min_price:.0f}–₹{self.cfg.max_price:,.0f} range",
            )

        if snap.avg_daily_volume < self.cfg.min_avg_volume:
            return ClassificationResult(
                TradeType.IGNORE, "Low liquidity (< 5L avg daily volume)"
            )

        if snap.adr_pct < 1.0 or snap.adr_pct > 8.0:
            return ClassificationResult(
                TradeType.IGNORE,
                f"ADR {snap.adr_pct:.2f}% outside safe 1%–8% bounds",
            )

        # 2. Hard Opening Noise & Midday Entry Freeze Blockers
        if time(9, 15) <= now < time(9, 25):
            return ClassificationResult(
                TradeType.IGNORE, "Opening 10-min noise window (09:15–09:25 IST)"
            )

        gap_and_go_window = time(9, 25) <= now <= time(10, 15)
        has_gap_and_go_qual = snap.is_gap_and_go_candidate or (
            1.5 <= abs(snap.gap_pct) <= 5.0
        )

        if time(9, 25) <= now < time(9, 30) and not has_gap_and_go_qual:
            return ClassificationResult(
                TradeType.IGNORE,
                "Opening noise window (09:25–09:30 IST reserved for Gap-and-Go)",
            )

        if time(12, 0) <= now < time(13, 30):
            return ClassificationResult(
                TradeType.IGNORE,
                "Midday Dead Zone 12:00–13:30 IST — Entry Freeze",
            )

        throttle = max(0.0, min(1.0, float(snap.size_throttle)))
        if throttle <= 0.0:
            return ClassificationResult(
                TradeType.IGNORE,
                "Regime 4 Deep Risk-Off: 100% Cash Preservation",
            )

        guard = AntiLossGuard(self.cfg)
        allocated_cnc_cap, _ = guard.resolve_throttled_limits(TradeType.SWING, throttle)
        allocated_mis_cap, _ = guard.resolve_throttled_limits(
            TradeType.INTRADAY, throttle
        )

        # 3. Check Swing Eligibility (Blocked in Regime >= 3)
        in_swing_window = (time(9, 30) <= now <= time(10, 15)) or (
            time(15, 0) <= now <= time(15, 15)
        )
        earnings_safe = (
            snap.days_to_earnings is None
            or snap.days_to_earnings > 3
            or snap.is_catalyst_day
        )
        adr_swing_ok = snap.adr_pct >= 3.0 or snap.is_catalyst_day
        swing_qty = floor(allocated_cnc_cap / snap.ltp)

        if (
            in_swing_window
            and self._swing_regime_allowed(snap)
            and self._cnc_price_allowed(snap, allocated_cnc_cap=allocated_cnc_cap)
            and snap.above_50_dma
            and snap.above_200_dma
            and adr_swing_ok
            and earnings_safe
            and swing_qty >= 1
        ):
            return ClassificationResult(
                TradeType.SWING,
                "Qualified for CNC Swing (Regime OK, ADR >= 3%, no near earnings)",
                max_qty=swing_qty,
            )

        # 4. Check Intraday Eligibility
        intraday_allowed = (
            snap.allowed_modes is None or "INTRADAY" in snap.allowed_modes
        )
        in_standard_mis_window = (time(9, 30) <= now < time(12, 0)) or (
            time(13, 30) <= now <= time(14, 30)
        )
        in_mis_window = in_standard_mis_window or (
            gap_and_go_window and has_gap_and_go_qual
        )
        mis_qty = floor(allocated_mis_cap / snap.ltp)

        if (
            intraday_allowed
            and in_mis_window
            and 1.0 <= snap.adr_pct <= 6.0
            and snap.rvol >= 1.2
            and mis_qty >= 1
        ):
            label = (
                "Qualified for Gap-and-Go MIS Intraday (09:25–10:15 window)"
                if time(9, 25) <= now < time(9, 30)
                else "Qualified for MIS Intraday (Active window, RVOL >= 1.2x, clean ADR)"
            )
            return ClassificationResult(
                TradeType.INTRADAY,
                label,
                max_qty=mis_qty,
            )

        return ClassificationResult(
            TradeType.IGNORE,
            "Does not meet Swing or Intraday classification criteria",
        )


__all__ = [
    "AntiLossGuard",
    "ClassificationResult",
    "IST",
    "MarketSnapshot",
    "RiskConfig",
    "TradeClassifier",
    "TradeType",
]
