"""Application configuration loaded via pydantic-settings."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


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


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
