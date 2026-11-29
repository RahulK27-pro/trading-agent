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
    gemini_model: str = "gemini-2.5-flash"

    telegram_bot_token: str = ""
    telegram_allowed_user_id: int = 0

    max_capital_per_trade: float = 10000.0
    max_daily_loss: float = 1500.0
    max_open_positions: int = 3
    max_slippage_pct: float = 0.3
    risk_per_trade_pct: float = 1.0
    proposal_ttl_seconds: int = 60
    cooldown_minutes: int = 15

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
