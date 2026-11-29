"""Official NSE Equity trading holiday calendar and trading-day guard."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import httpx

from app.db import now_ist

logger = logging.getLogger(__name__)

NSE_HOLIDAY_MASTER_URL = "https://www.nseindia.com/api/holiday-master?type=trading"

# Official NSE Capital Market (Equity) weekday trading holidays for 2025-2026.
BUILTIN_NSE_HOLIDAYS: dict[date, str] = {
    # 2025
    date(2025, 2, 26): "Mahashivratri",
    date(2025, 3, 14): "Holi",
    date(2025, 3, 31): "Id-Ul-Fitr (Ramadan Eid)",
    date(2025, 4, 10): "Shri Mahavir Jayanti",
    date(2025, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2025, 4, 18): "Good Friday",
    date(2025, 5, 1): "Maharashtra Day",
    date(2025, 8, 15): "Independence Day",
    date(2025, 8, 27): "Ganesh Chaturthi",
    date(2025, 10, 2): "Mahatma Gandhi Jayanti / Dussehra",
    date(2025, 10, 21): "Diwali Laxmi Pujan (Muhurat Trading)",
    date(2025, 10, 22): "Diwali-Balipratipada",
    date(2025, 11, 5): "Prakash Gurpurb Sri Guru Nanak Dev",
    date(2025, 12, 25): "Christmas",
    # 2026
    date(2026, 1, 15): "Municipal Corporation Election - Maharashtra",
    date(2026, 1, 26): "Republic Day",
    date(2026, 3, 3): "Holi",
    date(2026, 3, 26): "Shri Ram Navami",
    date(2026, 3, 31): "Shri Mahavir Jayanti",
    date(2026, 4, 3): "Good Friday",
    date(2026, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2026, 5, 1): "Maharashtra Day / Buddha Pournima",
    date(2026, 5, 28): "Bakri Id",
    date(2026, 6, 26): "Muharram",
    date(2026, 9, 14): "Ganesh Chaturthi",
    date(2026, 10, 2): "Mahatma Gandhi Jayanti",
    date(2026, 10, 20): "Dussehra",
    date(2026, 11, 10): "Diwali-Balipratipada",
    date(2026, 11, 24): "Prakash Gurpurb Sri Guru Nanak Dev",
    date(2026, 12, 25): "Christmas",
}

_remote_holidays_cache: dict[date, str] = {}
_remote_fetch_attempted_on: date | None = None


def _parse_nse_holiday_payload(payload: Any) -> dict[date, str]:
    """Extract Capital Market (CM) holidays from NSE holiday-master JSON."""
    if not isinstance(payload, dict):
        return {}
    cm_entries = payload.get("CM") or payload.get("CBM") or []
    if not isinstance(cm_entries, list):
        return {}

    parsed: dict[date, str] = {}
    for entry in cm_entries:
        if not isinstance(entry, dict):
            continue
        raw_date = str(entry.get("tradingDate") or "").strip()
        desc = str(entry.get("description") or "NSE Holiday").strip()
        if not raw_date:
            continue
        for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
            try:
                holiday_date = datetime.strptime(raw_date, fmt).date()
                parsed[holiday_date] = desc or "NSE Holiday"
                break
            except ValueError:
                continue
    return parsed


def _get_remote_holidays_cached(today: date) -> dict[date, str]:
    """Attempt a single daily cached fetch of NSE holiday JSON with short timeout."""
    global _remote_fetch_attempted_on, _remote_holidays_cache
    if _remote_fetch_attempted_on == today:
        return _remote_holidays_cache

    _remote_fetch_attempted_on = today
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.nseindia.com/resources/exchange-communication-holidays",
    }
    try:
        timeout = httpx.Timeout(connect=1.0, read=1.5, write=1.0, pool=1.0)
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(NSE_HOLIDAY_MASTER_URL, headers=headers)
            resp.raise_for_status()
            parsed = _parse_nse_holiday_payload(resp.json())
            if parsed:
                _remote_holidays_cache = parsed
    except Exception as exc:
        logger.debug("NSE holiday JSON fetch skipped/fell back to built-in set: %s", exc)

    return _remote_holidays_cache


def is_nse_trading_day(
    target_date: date | None = None,
    *,
    fetch_remote: bool = True,
) -> tuple[bool, str]:
    """Return ``(is_trading_day, reason)`` for NSE equity markets."""
    check_date = target_date or now_ist().date()

    if check_date.weekday() >= 5:
        return False, "Weekend"

    if check_date in BUILTIN_NSE_HOLIDAYS:
        return False, f"NSE Holiday: {BUILTIN_NSE_HOLIDAYS[check_date]}"

    if fetch_remote:
        remote_holidays = _get_remote_holidays_cached(now_ist().date())
        if check_date in remote_holidays:
            return False, f"NSE Holiday: {remote_holidays[check_date]}"

    return True, "Trading day"
