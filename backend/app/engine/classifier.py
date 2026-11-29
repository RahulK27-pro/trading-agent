"""Gate 1 (Intraday vs. Swing Classifier) and Gate 3 (Hardcoded Anti-Loss Engine)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from enum import Enum
from math import floor
from typing import Any, Optional

import pytz

IST = pytz.timezone("Asia/Kolkata")


class TradeType(str, Enum):
    SWING = "SWING"        # CNC Delivery
    INTRADAY = "INTRADAY"  # MIS Intraday
    IGNORE = "IGNORE"


@dataclass
class MarketSnapshot:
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
    is_gap_and_go_candidate: bool = False  # 2%-5% news gap setup allowed at 09:25-09:30
    gap_pct: float = 0.0


@dataclass
class RiskConfig:
    total_capital: float = 2000.0
    max_cnc_capital: float = 1900.0
    max_mis_capital: float = 3800.0  # Max 2x leverage
    max_risk_per_trade: float = 60.0
    max_daily_loss: float = 100.0
    max_open_positions: int = 1
    scaling_equity_threshold: float = 10000.0
    min_price: float = 100.0
    max_price: float = 1850.0
    min_avg_volume: int = 500_000
    cnc_round_trip_fee: float = 39.70
    mis_round_trip_fee: float = 13.20
    max_fee_to_profit_ratio: float = 0.20
    drawdown_pause_pct: float = 15.0
    max_intraday_entries_per_day: int = 2
    max_swing_entries_per_day: int = 1

    @classmethod
    def from_settings(
        cls, settings: Any, *, current_equity: float | None = None
    ) -> RiskConfig:
        """Build RiskConfig from runtime Settings with ₹10k equity scaling."""
        total_cap = float(getattr(settings, "total_capital", 2000.0))
        equity = current_equity if current_equity is not None else total_cap
        threshold = float(getattr(settings, "scaling_equity_threshold", 10000.0))
        base_max_pos = int(getattr(settings, "max_open_positions", 1))
        effective_max_pos = base_max_pos if equity < threshold else max(base_max_pos, 2)

        return cls(
            total_capital=total_cap,
            max_cnc_capital=float(getattr(settings, "max_cnc_capital", 1900.0)),
            max_mis_capital=float(getattr(settings, "max_mis_capital", 3800.0)),
            max_risk_per_trade=float(getattr(settings, "max_risk_per_trade", 60.0)),
            max_daily_loss=abs(float(getattr(settings, "max_daily_loss", 100.0))),
            max_open_positions=effective_max_pos,
            scaling_equity_threshold=threshold,
            min_price=float(getattr(settings, "min_stock_price", 100.0)),
            max_price=float(getattr(settings, "max_stock_price", 1850.0)),
            min_avg_volume=int(getattr(settings, "min_avg_daily_volume", 500_000)),
            cnc_round_trip_fee=float(getattr(settings, "cnc_round_trip_fee", 39.70)),
            mis_round_trip_fee=float(getattr(settings, "mis_round_trip_fee", 13.20)),
            max_fee_to_profit_ratio=float(
                getattr(settings, "max_fee_to_profit_ratio", 0.20)
            ),
            drawdown_pause_pct=float(getattr(settings, "drawdown_pause_pct", 15.0)),
        )


@dataclass
class ClassificationResult:
    trade_type: TradeType
    reason: str
    max_qty: int = 0


class TradeClassifier:
    """Gate 1: Classifies a watchlist stock into SWING, INTRADAY, or IGNORE."""

    def __init__(self, config: RiskConfig = RiskConfig()):
        self.cfg = config

    def _now_ist(self) -> time:
        return datetime.now(IST).time()

    def classify(
        self, snap: MarketSnapshot, current_time: Optional[time] = None
    ) -> ClassificationResult:
        now = current_time or self._now_ist()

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

        # 2. Hard Opening Noise Blocker:
        #    - 09:15–09:25 IST is strictly blocked for all strategies.
        #    - 09:25–09:30 IST is allowed ONLY for qualifying Gap-and-Go (2%-5% gap) setups.
        if time(9, 15) <= now < time(9, 25):
            return ClassificationResult(
                TradeType.IGNORE, "Opening 10-min noise window (09:15–09:25 IST)"
            )

        gap_and_go_window = time(9, 25) <= now <= time(10, 15)
        has_gap_and_go_qual = snap.is_gap_and_go_candidate or (
            2.0 <= abs(snap.gap_pct) <= 5.0
        )

        if time(9, 25) <= now < time(9, 30) and not has_gap_and_go_qual:
            return ClassificationResult(
                TradeType.IGNORE,
                "Opening noise window (09:25–09:30 IST reserved for Gap-and-Go)",
            )

        # 3. Check Swing Eligibility (Takes priority in bullish Nifty regime)
        in_swing_window = (time(9, 30) <= now <= time(10, 15)) or (
            time(15, 0) <= now <= time(15, 20)
        )
        earnings_safe = snap.days_to_earnings is None or snap.days_to_earnings > 3
        swing_qty = floor(self.cfg.max_cnc_capital / snap.ltp)

        if (
            in_swing_window
            and snap.nifty_above_20_ema
            and snap.nifty_above_50_ema
            and snap.above_50_dma
            and snap.above_200_dma
            and snap.adr_pct >= 3.0
            and earnings_safe
            and swing_qty >= 1
        ):
            return ClassificationResult(
                TradeType.SWING,
                "Qualified for CNC Swing (Bullish regime, ADR >= 3%, no near earnings)",
                max_qty=swing_qty,
            )

        # 4. Check Intraday Eligibility
        in_standard_mis_window = (time(9, 30) <= now <= time(12, 0)) or (
            time(14, 0) <= now <= time(14, 30)
        )
        in_mis_window = in_standard_mis_window or (
            gap_and_go_window and has_gap_and_go_qual
        )
        mis_qty = floor(self.cfg.max_mis_capital / snap.ltp)

        if (
            in_mis_window
            and 1.5 <= snap.adr_pct <= 4.0
            and snap.rvol >= 2.0
            and mis_qty >= 1
        ):
            label = (
                "Qualified for Gap-and-Go MIS Intraday (09:25–10:15 window)"
                if time(9, 25) <= now < time(9, 30)
                else "Qualified for MIS Intraday (Active window, RVOL >= 2x, clean ADR)"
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


class AntiLossGuard:
    """Gate 3: Hardcoded mathematical checks that LLMs cannot override."""

    def __init__(self, config: RiskConfig = RiskConfig()):
        self.cfg = config

    def fee_for_trade_type(self, trade_type: TradeType) -> float:
        return (
            self.cfg.cnc_round_trip_fee
            if trade_type == TradeType.SWING
            else self.cfg.mis_round_trip_fee
        )

    def compute_metrics(
        self,
        trade_type: TradeType,
        entry: float,
        stop_loss: float,
        target: float,
        qty: int,
    ) -> dict[str, float]:
        """Compute round-trip fee, gross/net profit, total risk, and net R:R."""
        fee = self.fee_for_trade_type(trade_type)
        risk_per_share = abs(entry - stop_loss)
        reward_per_share = abs(target - entry)
        gross_profit = reward_per_share * qty
        net_profit = gross_profit - fee
        total_risk = (risk_per_share * qty) + fee
        net_rr = (net_profit / total_risk) if total_risk > 0 else 0.0
        return {
            "fee": round(fee, 2),
            "gross_profit": round(gross_profit, 2),
            "net_profit": round(net_profit, 2),
            "total_risk": round(total_risk, 2),
            "net_rr": round(net_rr, 2),
        }

    def validate_proposal(
        self,
        trade_type: TradeType,
        entry: float,
        stop_loss: float,
        target: float,
        adr_points: float,
        daily_realized_loss: float,
        consecutive_losses: int,
        open_positions: int,
        is_episodic_pivot: bool = False,
        *,
        daily_swing_entries: int = 0,
        daily_intraday_entries: int = 0,
        peak_equity: float | None = None,
        current_equity: float | None = None,
    ) -> tuple[bool, str, int]:
        """Returns (is_valid, reason, calculated_qty)."""
        if trade_type == TradeType.IGNORE:
            return False, "Ignored candidate cannot be traded", 0

        if open_positions >= self.cfg.max_open_positions:
            return (
                False,
                f"Max {self.cfg.max_open_positions} open position(s) allowed on current capital",
                0,
            )

        if (
            trade_type == TradeType.SWING
            and daily_swing_entries >= self.cfg.max_swing_entries_per_day
        ):
            return (
                False,
                f"Max {self.cfg.max_swing_entries_per_day} Swing entry/day limit reached",
                0,
            )

        if (
            trade_type == TradeType.INTRADAY
            and daily_intraday_entries >= self.cfg.max_intraday_entries_per_day
        ):
            return (
                False,
                f"Max {self.cfg.max_intraday_entries_per_day} Intraday entries/day limit reached",
                0,
            )

        if (
            peak_equity is not None
            and current_equity is not None
            and peak_equity > 0
        ):
            drawdown_pct = ((peak_equity - current_equity) / peak_equity) * 100.0
            if drawdown_pct >= self.cfg.drawdown_pause_pct:
                return (
                    False,
                    f"Account drawdown {drawdown_pct:.2f}% reached -{self.cfg.drawdown_pause_pct:.0f}% PAUSED circuit breaker",
                    0,
                )

        if daily_realized_loss >= self.cfg.max_daily_loss:
            return (
                False,
                f"Daily loss circuit breaker hit (-₹{daily_realized_loss:.2f})",
                0,
            )

        if consecutive_losses >= 2:
            return False, "2 consecutive losses today — trading locked", 0

        risk_per_share = abs(entry - stop_loss)
        reward_per_share = abs(target - entry)

        if risk_per_share <= 0:
            return False, "Invalid stop-loss distance", 0

        # 1. Qullamaggie 1x ADR Stop-Distance Filter (1.5x ATR/ADR for EP)
        max_adr_mult = 1.5 if is_episodic_pivot else 1.0
        if adr_points > 0 and risk_per_share > (adr_points * max_adr_mult):
            return (
                False,
                f"Stop distance exceeds {max_adr_mult}x {'ATR' if is_episodic_pivot else 'ADR'} — chart too wide",
                0,
            )

        # 2. Calculate Integer Quantity within Capital & ₹60 Risk Cap
        max_cap = (
            self.cfg.max_cnc_capital
            if trade_type == TradeType.SWING
            else self.cfg.max_mis_capital
        )
        qty_by_capital = floor(max_cap / entry)
        qty_by_risk = floor(self.cfg.max_risk_per_trade / risk_per_share)
        qty = min(qty_by_capital, qty_by_risk)

        if qty < 1:
            return False, "Position size < 1 share after ₹60 risk cap", 0

        # 3. Fee-Adjusted Risk:Reward Check
        fee = self.fee_for_trade_type(trade_type)
        gross_profit = reward_per_share * qty
        net_profit = gross_profit - fee
        total_risk = (risk_per_share * qty) + fee

        if gross_profit <= 0 or (fee / gross_profit) > self.cfg.max_fee_to_profit_ratio:
            return (
                False,
                f"Fee drag too high (₹{fee:.2f} > 20% of ₹{gross_profit:.2f} target)",
                0,
            )

        min_rr = 2.5 if trade_type == TradeType.SWING else 2.0
        actual_rr = net_profit / total_risk

        if actual_rr < min_rr:
            return (
                False,
                f"Net R:R ({actual_rr:.2f}) below minimum {min_rr:.1f}",
                0,
            )

        return (
            True,
            f"Passed all anti-loss checks (Net R:R {actual_rr:.2f}, Qty {qty})",
            qty,
        )
