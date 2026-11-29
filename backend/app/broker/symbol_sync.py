"""Daily ISIN-based instrument synchronization between Upstox, Groww, and Supabase watchlist."""

from __future__ import annotations

import asyncio
import csv
import gzip
import io
import json
import logging
from typing import Any

import httpx
from supabase import Client

from app.db import get_supabase

logger = logging.getLogger(__name__)

UPSTOX_INSTRUMENTS_URL = (
    "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
)
GROWW_INSTRUMENTS_URL = (
    "https://growwapi-assets.groww.in/instruments/instrument.csv"
)


def _parse_upstox_instruments(raw_bytes: bytes) -> dict[str, str]:
    """Decompress (if gzipped) and index Upstox NSE EQ instruments by ISIN."""
    payload = gzip.decompress(raw_bytes) if raw_bytes[:2] == b"\x1f\x8b" else raw_bytes
    records: list[dict[str, Any]] = json.loads(payload.decode("utf-8"))

    isin_to_key: dict[str, str] = {}
    for item in records:
        if (
            item.get("segment") == "NSE_EQ"
            and item.get("instrument_type") == "EQ"
        ):
            isin = str(item.get("isin") or "").strip().upper()
            instrument_key = str(item.get("instrument_key") or "").strip()
            if isin and instrument_key:
                isin_to_key.setdefault(isin, instrument_key)
    return isin_to_key


def _parse_groww_instruments(csv_text: str) -> dict[str, str]:
    """Parse Groww CSV master and index NSE CASH equity symbols by ISIN."""
    isin_to_symbol: dict[str, str] = {}
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        exchange = str(row.get("exchange") or "").strip().upper()
        segment = str(row.get("segment") or "").strip().upper()
        instrument_type = str(row.get("instrument_type") or "").strip().upper()
        isin = str(row.get("isin") or "").strip().upper()

        if (
            exchange == "NSE"
            and segment == "CASH"
            and instrument_type in ("EQ", "EQUITY", "")
            and isin
        ):
            groww_symbol = str(
                row.get("groww_symbol") or row.get("trading_symbol") or ""
            ).strip()
            if groww_symbol:
                isin_to_symbol.setdefault(isin, groww_symbol)
    return isin_to_symbol


async def sync_watchlist_symbols(
    supabase_client: Client | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    """Download Upstox & Groww instrument masters and sync active watchlist ISIN mappings.

    Returns counts: ``active_count``, ``matched_upstox``, ``matched_groww``, and ``updated``.
    """
    sb = supabase_client if supabase_client is not None else get_supabase()
    owns_client = http_client is None
    client = (
        http_client
        if http_client is not None
        else httpx.AsyncClient(timeout=60.0, follow_redirects=True)
    )

    try:
        upstox_resp, groww_resp = await asyncio.gather(
            client.get(UPSTOX_INSTRUMENTS_URL),
            client.get(GROWW_INSTRUMENTS_URL),
        )
        upstox_resp.raise_for_status()
        groww_resp.raise_for_status()
    finally:
        if owns_client:
            await client.aclose()

    upstox_map = _parse_upstox_instruments(upstox_resp.content)
    groww_map = _parse_groww_instruments(groww_resp.text)
    logger.info(
        "Loaded instrument masters: upstox_eq=%d, groww_eq=%d",
        len(upstox_map),
        len(groww_map),
    )

    watchlist_resp = await asyncio.to_thread(
        lambda: sb.table("watchlist")
        .select("id, symbol, isin, upstox_key, groww_symbol")
        .eq("is_active", True)
        .execute()
    )
    rows: list[dict[str, Any]] = list(watchlist_resp.data or [])

    matched_upstox = 0
    matched_groww = 0
    updated = 0

    for row in rows:
        isin = str(row.get("isin") or "").strip().upper()
        if not isin:
            continue

        upstox_key = upstox_map.get(isin)
        groww_symbol = groww_map.get(isin)

        if upstox_key:
            matched_upstox += 1
        if groww_symbol:
            matched_groww += 1

        updates: dict[str, str] = {}
        if upstox_key and upstox_key != row.get("upstox_key"):
            updates["upstox_key"] = upstox_key
        if groww_symbol and groww_symbol != row.get("groww_symbol"):
            updates["groww_symbol"] = groww_symbol

        if updates:
            row_id = row["id"]
            await asyncio.to_thread(
                lambda rid=row_id, payload=updates: sb.table("watchlist")
                .update(payload)
                .eq("id", rid)
                .execute()
            )
            updated += 1

    counts = {
        "active_count": len(rows),
        "matched_upstox": matched_upstox,
        "matched_groww": matched_groww,
        "updated": updated,
    }
    logger.info("Watchlist symbol sync complete: %s", counts)
    return counts
