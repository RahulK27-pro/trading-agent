"""Shared Supabase client factory and IST timezone helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from supabase import Client, create_client

IST = ZoneInfo("Asia/Kolkata")

_supabase_client: Optional[Client] = None


def get_supabase(url: str | None = None, service_key: str | None = None) -> Client:
    """Return a cached Supabase service-role client (initializing on first call)."""
    global _supabase_client
    if _supabase_client is None:
        if not url or not service_key:
            raise RuntimeError(
                "Supabase client not initialized. Provide url and service_key on first call."
            )
        _supabase_client = create_client(url, service_key)
    return _supabase_client


def set_supabase_client(client: Client | None) -> None:
    """Override or reset the cached Supabase client (useful for tests)."""
    global _supabase_client
    _supabase_client = client


def now_utc() -> datetime:
    """Return timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def now_ist() -> datetime:
    """Return timezone-aware Asia/Kolkata datetime."""
    return datetime.now(IST)
