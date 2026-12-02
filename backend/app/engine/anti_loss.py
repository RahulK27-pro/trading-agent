"""Gate 3 deterministic Anti-Loss Engine, multi-tier RiskConfig, and Groww fee guardrails."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import floor
from typing import Any

from app.config import (
    AccountTier,
    TradeMode,
    calculate_groww_round_trip_fee,
    detect_account_tier,
    get_tier_specs,
)


class TradeType(str, Enum):
    """Execution bucket for classified trade proposals."""

    SWING = "SWING"        # CNC Delivery
    INTRADAY = "INTRADAY"  # MIS Intraday
    IGNORE = "IGNORE"


@dataclass
class RiskConfig:
    """Tier-aware capital, leverage, price, and risk configuration."""

    total_capital: float = 2000.0
    max_cnc_capital: float = 1900.0
    max_mis_capital: float = 3800.0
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
    account_tier: AccountTier = "PHASE_1"
    use_dynamic_fees: bool = False
    max_mis_leverage: float = 2.25
    cnc_min_price: float = 100.0
    cnc_max_price: float = 750.0
    cnc_high_conviction_max_price: float = 1850.0
    swing_breakeven_pct: float = 6.0
    intraday_breakeven_r: float = 1.5
    max_daily_loss_pct: float = 5.0

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        current_equity: float | None = None,
        use_dynamic_fees: bool = True,
    ) -> RiskConfig:
        """Build tier-aware RiskConfig from runtime Settings and current equity."""
        total_cap = float(getattr(settings, "total_capital", 2000.0))
        equity = max(0.0, float(current_equity) if current_equity is not None else total_cap)
        threshold = float(getattr(settings, "scaling_equity_threshold", 10000.0))

        tier: AccountTier = (
            settings.get_account_tier(equity)
            if hasattr(settings, "get_account_tier")
            else detect_account_tier(equity)
        )
        specs = (
            settings.get_tier_specs(equity)
            if hasattr(settings, "get_tier_specs")
            else get_tier_specs(equity)
        )

        min_price = float(getattr(settings, "min_stock_price", 100.0))
        max_price = float(getattr(settings, "max_stock_price", 1850.0))

        if tier == "PHASE_1":
            max_open_positions = 1
            max_cnc_capital = max(
                float(getattr(settings, "max_cnc_capital", 1900.0)),
                round(equity * 0.95, 2),
            )
            max_mis_capital = max(
                float(getattr(settings, "max_mis_capital", 3800.0)),
                round(equity * specs.max_mis_leverage, 2),
            )
            max_risk_per_trade = 60.0
            max_daily_loss = 100.0
            cnc_min_price = float(getattr(settings, "phase1_cnc_min_price", specs.cnc_min_price))
            cnc_max_price = float(
                getattr(settings, "phase1_cnc_max_price", specs.cnc_max_price or 750.0)
            )
            cnc_hc_max_price = float(
                getattr(
                    settings,
                    "phase1_cnc_high_conviction_max_price",
                    specs.cnc_high_conviction_max_price or 1850.0,
                )
            )
            max_intraday_entries = 2
            max_swing_entries = 1
        else:
            max_open_positions = int(specs.max_open_positions)
            max_cnc_capital = round(equity * 0.95, 2)
            max_mis_capital = round(equity * specs.max_mis_leverage, 2)
            max_risk_per_trade = round(equity * (specs.risk_pct / 100.0), 2)
            max_daily_loss = round(equity * (specs.daily_loss_pct / 100.0), 2)
            cnc_min_price = float(specs.cnc_min_price)
            cnc_max_price = max_price
            cnc_hc_max_price = max_price
            max_intraday_entries = max(2, max_open_positions)
            max_swing_entries = max(1, max_open_positions)

        return cls(
            total_capital=total_cap,
            max_cnc_capital=max_cnc_capital,
            max_mis_capital=max_mis_capital,
            max_risk_per_trade=max_risk_per_trade,
            max_daily_loss=abs(max_daily_loss),
            max_open_positions=max_open_positions,
            scaling_equity_threshold=threshold,
            min_price=min_price,
            max_price=max_price,
            min_avg_volume=int(getattr(settings, "min_avg_daily_volume", 500_000)),
            cnc_round_trip_fee=float(getattr(settings, "cnc_round_trip_fee", 39.70)),
            mis_round_trip_fee=float(getattr(settings, "mis_round_trip_fee", 13.20)),
            max_fee_to_profit_ratio=float(getattr(settings, "max_fee_to_profit_ratio", 0.20)),
            drawdown_pause_pct=float(getattr(settings, "drawdown_pause_pct", 15.0)),
            max_intraday_entries_per_day=max_intraday_entries,
            max_swing_entries_per_day=max_swing_entries,
            account_tier=tier,
            use_dynamic_fees=use_dynamic_fees,
            max_mis_leverage=float(specs.max_mis_leverage),
            cnc_min_price=cnc_min_price,
            cnc_max_price=cnc_max_price,
            cnc_high_conviction_max_price=cnc_hc_max_price,
            swing_breakeven_pct=6.0,
            intraday_breakeven_r=1.5,
            max_daily_loss_pct=float(specs.daily_loss_pct),
        )


class AntiLossGuard:
    """Gate 3: Hardcoded mathematical checks that LLMs cannot override."""

    def __init__(self, config: RiskConfig = RiskConfig()) -> None:
        self.cfg = config

    def fee_for_trade_type(self, trade_type: TradeType) -> float:
        """Return static configured round-trip fee for a trade type."""
        return (
            self.cfg.cnc_round_trip_fee
            if trade_type == TradeType.SWING
            else self.cfg.mis_round_trip_fee
        )

    def fee_for_trade(
        self,
        trade_type: TradeType,
        order_value: float = 0.0,
        num_exits: int = 1,
    ) -> float:
        """Return exact Groww dynamic round-trip fee when enabled, else static fee."""
        if self.cfg.use_dynamic_fees and order_value > 0.0:
            mode: TradeMode = "CNC" if trade_type == TradeType.SWING else "MIS"
            return calculate_groww_round_trip_fee(order_value, mode, num_exits)
        return self.fee_for_trade_type(trade_type)

    def compute_metrics(
        self,
        trade_type: TradeType,
        entry: float,
        stop_loss: float,
        target: float,
        qty: int,
        *,
        num_exits: int = 1,
    ) -> dict[str, float]:
        """Compute round-trip fee, gross/net profit, total risk, and net R:R."""
        order_value = max(0.0, float(entry) * max(0, int(qty)))
        fee = self.fee_for_trade(trade_type, order_value=order_value, num_exits=num_exits)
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

    def _check_account_breakers(
        self,
        trade_type: TradeType,
        *,
        daily_realized_loss: float,
        consecutive_losses: int,
        open_positions: int,
        daily_swing_entries: int,
        daily_intraday_entries: int,
        peak_equity: float | None,
        current_equity: float | None,
    ) -> str | None:
        """Return rejection reason if any account or daily circuit breaker is tripped."""
        if open_positions >= self.cfg.max_open_positions:
            return (
                f"Max {self.cfg.max_open_positions} open position(s) allowed on current capital"
            )
        if (
            trade_type == TradeType.SWING
            and daily_swing_entries >= self.cfg.max_swing_entries_per_day
        ):
            return f"Max {self.cfg.max_swing_entries_per_day} Swing entry/day limit reached"
        if (
            trade_type == TradeType.INTRADAY
            and daily_intraday_entries >= self.cfg.max_intraday_entries_per_day
        ):
            return (
                f"Max {self.cfg.max_intraday_entries_per_day} Intraday entries/day limit reached"
            )
        if peak_equity is not None and current_equity is not None and peak_equity > 0:
            drawdown_pct = ((peak_equity - current_equity) / peak_equity) * 100.0
            if drawdown_pct >= self.cfg.drawdown_pause_pct:
                return (
                    f"Account drawdown {drawdown_pct:.2f}% reached "
                    f"-{self.cfg.drawdown_pause_pct:.0f}% PAUSED circuit breaker"
                )
        if daily_realized_loss >= self.cfg.max_daily_loss:
            return f"Daily loss circuit breaker hit (-₹{daily_realized_loss:.2f})"
        if consecutive_losses >= 2:
            return "2 consecutive losses today — trading locked"
        return None

    def resolve_throttled_limits(
        self, trade_type: TradeType, size_throttle: float = 1.0
    ) -> tuple[float, float]:
        """Compute regime-throttled capital allocation and rupee risk cap.

        In PHASE_1, Groww's fixed fees make sub-₹1,900 CNC and sub-₹3,500 MIS
        orders mathematically unviable, so capital stays at the tier floor
        while Regime 3 gently throttles max rupee risk to >= ₹45.0.
        """
        throttle = max(0.0, min(1.0, float(size_throttle)))
        if throttle <= 0.0 or trade_type == TradeType.IGNORE:
            return 0.0, 0.0

        base_cap = (
            self.cfg.max_cnc_capital
            if trade_type == TradeType.SWING
            else self.cfg.max_mis_capital
        )
        if self.cfg.account_tier == "PHASE_1":
            allocated_cap = base_cap
            if throttle >= 0.75:
                max_rupee_risk = max(60.0, self.cfg.max_risk_per_trade)
            else:
                max_rupee_risk = max(45.0, self.cfg.max_risk_per_trade * throttle)
            return allocated_cap, max_rupee_risk

        return base_cap * throttle, self.cfg.max_risk_per_trade * throttle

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
        size_throttle: float = 1.0,
        num_exits: int = 1,
    ) -> tuple[bool, str, int]:
        """Validate trade risk geometry, sizing, fees, and breakers.

        Returns ``(is_valid, reason, calculated_qty)``.
        """
        if trade_type == TradeType.IGNORE:
            return False, "Ignored candidate cannot be traded", 0

        if size_throttle <= 0.0:
            return False, "Regime 4 Deep Risk-Off: 100% Cash Preservation", 0

        breaker_reason = self._check_account_breakers(
            trade_type,
            daily_realized_loss=daily_realized_loss,
            consecutive_losses=consecutive_losses,
            open_positions=open_positions,
            daily_swing_entries=daily_swing_entries,
            daily_intraday_entries=daily_intraday_entries,
            peak_equity=peak_equity,
            current_equity=current_equity,
        )
        if breaker_reason is not None:
            return False, breaker_reason, 0

        risk_per_share = abs(entry - stop_loss)
        reward_per_share = abs(target - entry)
        if entry <= 0.0 or risk_per_share <= 0.0:
            return False, "Invalid stop-loss distance", 0

        # 1. Qullamaggie 1x ADR Stop-Distance Filter (1.5x ATR/ADR for EP)
        max_adr_mult = 1.5 if is_episodic_pivot else 1.0
        if adr_points > 0 and risk_per_share > (adr_points * max_adr_mult):
            return (
                False,
                f"Stop distance exceeds {max_adr_mult}x "
                f"{'ATR' if is_episodic_pivot else 'ADR'} — chart too wide",
                0,
            )

        # 2. Integer quantity within Regime-throttled capital & rupee risk cap
        allocated_cap, max_rupee_risk = self.resolve_throttled_limits(
            trade_type, size_throttle
        )

        qty_by_capital = floor(allocated_cap / entry)
        qty_by_risk = floor(max_rupee_risk / risk_per_share)
        qty = min(qty_by_capital, qty_by_risk)

        if qty < 1:
            return False, f"Position size < 1 share after ₹{max_rupee_risk:.0f} risk cap", 0

        # 3. Dynamic or static fee calculation with single fee-inclusive cap refinement
        fee = self.fee_for_trade(
            trade_type, order_value=qty * entry, num_exits=num_exits
        )
        if self.cfg.use_dynamic_fees:
            fee_capped_qty = min(qty, floor(max(0.0, allocated_cap - fee) / entry))
            if fee_capped_qty != qty:
                qty = fee_capped_qty
                if qty < 1:
                    return (
                        False,
                        f"Position size < 1 share after ₹{fee:.2f} fee-inclusive cap",
                        0,
                    )
                fee = self.fee_for_trade(
                    trade_type, order_value=qty * entry, num_exits=num_exits
                )

        # 4. Fee-adjusted Risk:Reward Check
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
