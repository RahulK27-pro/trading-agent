"""Application configuration, capital tiers, and Groww fee calculator."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

AccountTier = Literal["PHASE_1", "PHASE_2", "PHASE_3"]
TradeMode = Literal["CNC", "MIS"]

PHASE_1_MAX_EQUITY = 25_000.0
PHASE_2_MAX_EQUITY = 100_000.0

GROWW_CNC_DP_CHARGE_INR = 23.60  # ₹20 + 18% GST per sell transaction
GROWW_GST_RATE = 0.18
NSE_EXCHANGE_TXN_RATE = 0.0000307
SEBI_TURNOVER_RATE = 0.000001
IPFT_FEE_RATE = 0.000001


@dataclass(frozen=True)
class TierSpecs:
    """Deterministic capital, leverage, price, and risk specs for an account tier."""

    tier: AccountTier
    max_open_positions: int
    cnc_min_price: float
    cnc_max_price: float | None
    cnc_high_conviction_max_price: float | None
    max_mis_leverage: float
    max_risk_per_trade_inr: float
    risk_pct: float
    daily_loss_pct: float
    feature_flags: dict[str, bool]


def detect_account_tier(equity: float) -> AccountTier:
    """Map current account equity (INR) to Phase 1, Phase 2, or Phase 3."""
    if equity < PHASE_1_MAX_EQUITY:
        return "PHASE_1"
    if equity < PHASE_2_MAX_EQUITY:
        return "PHASE_2"
    return "PHASE_3"


def get_tier_feature_flags(tier: AccountTier) -> dict[str, bool]:
    """Return deterministic strategy and execution feature flags for a tier."""
    is_phase_1 = tier == "PHASE_1"
    return {
        "CONNORS_RSI2": not is_phase_1,
        "BOLLINGER_ZSCORE": not is_phase_1,
        "VWAP_2SD_FADE": not is_phase_1,
        "CNC_PARTIAL_TRIMS": not is_phase_1,
        "DARVAS_BOX": True,
        "AVWAP_PULLBACK": True,
    }


def get_tier_specs(equity: float, tier_override: AccountTier | None = None) -> TierSpecs:
    """Return full capital, risk, and feature specifications for the given equity."""
    tier = tier_override if tier_override in ("PHASE_1", "PHASE_2", "PHASE_3") else detect_account_tier(equity)
    flags = get_tier_feature_flags(tier)

    if tier == "PHASE_1":
        return TierSpecs(
            tier="PHASE_1",
            max_open_positions=1,
            cnc_min_price=100.0,
            cnc_max_price=750.0,
            cnc_high_conviction_max_price=1850.0,
            max_mis_leverage=2.25,
            max_risk_per_trade_inr=60.0,
            risk_pct=3.0,
            daily_loss_pct=5.0,
            feature_flags=flags,
        )

    if tier == "PHASE_2":
        risk_pct = 1.5
        return TierSpecs(
            tier="PHASE_2",
            max_open_positions=3,
            cnc_min_price=100.0,
            cnc_max_price=None,
            cnc_high_conviction_max_price=None,
            max_mis_leverage=2.0,
            max_risk_per_trade_inr=round(max(0.0, equity) * (risk_pct / 100.0), 2),
            risk_pct=risk_pct,
            daily_loss_pct=2.0,
            feature_flags=flags,
        )

    risk_pct = 1.0
    return TierSpecs(
        tier="PHASE_3",
        max_open_positions=6,
        cnc_min_price=100.0,
        cnc_max_price=None,
        cnc_high_conviction_max_price=None,
        max_mis_leverage=1.0,
        max_risk_per_trade_inr=round(max(0.0, equity) * (risk_pct / 100.0), 2),
        risk_pct=risk_pct,
        daily_loss_pct=2.0,
        feature_flags=flags,
    )


def effective_mis_capital(equity: float, tier_override: AccountTier | None = None) -> float:
    """Compute effective MIS buying power from equity and tier leverage cap."""
    if equity <= 0:
        return 0.0
    specs = get_tier_specs(equity, tier_override=tier_override)
    return round(equity * specs.max_mis_leverage, 2)


def _groww_leg_brokerage(leg_value: float) -> float:
    """Compute Groww equity brokerage for a single order leg (₹5 min, ₹20 max, 0.1%)."""
    return min(20.0, max(5.0, leg_value * 0.001))


def calculate_groww_round_trip_fee(
    order_value: float,
    mode: TradeMode,
    num_exits: int = 1,
) -> float:
    """Compute exact Groww NSE equity round-trip transaction cost in INR."""
    if order_value <= 0:
        return 0.0

    exits = max(1, int(num_exits))
    buy_brokerage = _groww_leg_brokerage(order_value)
    exit_leg_value = order_value / exits
    sell_brokerage = _groww_leg_brokerage(exit_leg_value)
    brokerage = buy_brokerage + (exits * sell_brokerage)

    if mode == "CNC":
        dp_charge = GROWW_CNC_DP_CHARGE_INR * exits
        stt = order_value * 0.001 * 2.0
        stamp_duty = order_value * 0.00015
    else:
        dp_charge = 0.0
        stt = order_value * 0.00025
        stamp_duty = order_value * 0.00003

    exchange_txn = order_value * NSE_EXCHANGE_TXN_RATE * 2.0
    sebi_fee = order_value * SEBI_TURNOVER_RATE * 2.0
    ipft_fee = order_value * IPFT_FEE_RATE * 2.0
    gst = GROWW_GST_RATE * (brokerage + exchange_txn + sebi_fee + ipft_fee)

    total = brokerage + dp_charge + stt + stamp_duty + exchange_txn + sebi_fee + ipft_fee + gst
    return round(total, 2)


class Settings(BaseSettings):
    """Runtime settings for the trading-agent backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    paper_trading: bool = True
    host: str = "0.0.0.0"
    port: int = 8000
    api_bearer_token: str = "change_me"
    cors_origins: str = "http://localhost:3000"

    upstox_analytics_token: str = ""
    groww_api_key: str = ""
    groww_api_secret: str = ""
    groww_totp_secret: str = ""

    supabase_url: str = ""
    supabase_service_key: str = ""

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash"

    telegram_bot_token: str = ""
    telegram_allowed_user_id: int = 0

    # RULEBOOK.md ₹2,000 Capital & Risk Constraints
    total_capital: float = 2000.0
    max_cnc_capital: float = 1900.0
    max_mis_capital: float = 3800.0
    max_capital_per_trade: float = 3800.0
    max_risk_per_trade: float = 60.0
    max_daily_loss: float = 100.0
    max_open_positions: int = 1
    scaling_equity_threshold: float = 10000.0
    max_slippage_pct: float = 0.3
    risk_per_trade_pct: float = 3.0
    min_stock_price: float = 100.0
    max_stock_price: float = 1850.0
    min_avg_daily_volume: int = 500_000
    cnc_round_trip_fee: float = 39.70
    mis_round_trip_fee: float = 13.20
    max_fee_to_profit_ratio: float = 0.20
    drawdown_pause_pct: float = 15.0
    equity_variance_pause_pct: float = 2.0

    # Unified Multi-Tier Capital & Phase 1 Bounds
    account_tier_override: AccountTier | None = None
    phase1_cnc_min_price: float = 100.0
    phase1_cnc_max_price: float = 750.0
    phase1_cnc_high_conviction_max_price: float = 1850.0
    phase1_mis_leverage: float = 2.25

    proposal_ttl_seconds: int = 60
    cooldown_minutes: int = 15

    # Nifty 200 bulk seeding & Stage 1 batch quote screener
    screener_enabled: bool = True
    screener_max_active_keys: int = 80
    screener_quote_chunk_size: int = 100
    auto_seed_nifty200_if_empty: bool = True

    @property
    def cors_origin_list(self) -> list[str]:
        """Parse comma-separated CORS origins into a clean list."""
        return [
            origin.strip()
            for origin in self.cors_origins.split(",")
            if origin.strip()
        ]

    def get_account_tier(self, equity: float | None = None) -> AccountTier:
        """Resolve active account tier, honoring optional account_tier_override."""
        if self.account_tier_override in ("PHASE_1", "PHASE_2", "PHASE_3"):
            return self.account_tier_override
        resolved_equity = self.total_capital if equity is None else equity
        return detect_account_tier(resolved_equity)

    def get_tier_specs(self, equity: float | None = None) -> TierSpecs:
        """Return TierSpecs for the supplied or configured equity."""
        resolved_equity = self.total_capital if equity is None else equity
        return get_tier_specs(resolved_equity, tier_override=self.account_tier_override)

    def effective_mis_capital(self, equity: float | None = None) -> float:
        """Return effective MIS buying power using equity and tier leverage."""
        resolved_equity = self.total_capital if equity is None else equity
        return effective_mis_capital(resolved_equity, tier_override=self.account_tier_override)


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
