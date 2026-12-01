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
NIFTY_200_CSV_URL = (
    "https://www.niftyindices.com/IndexConstituent/ind_nifty200list.csv"
)
NIFTY_200_FALLBACK_URL = (
    "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv"
)

_NIFTY_CSV_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/csv,text/plain,*/*",
}

_SUSPENDED_STATUSES = {"SUSPENDED", "INACTIVE", "DELISTED", "DISABLED"}
_SURVEILLANCE_SERIES = {"BE", "BZ", "SM", "ST"}


async def _download_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    retries: int = 3,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Download ``url`` with exponential backoff on transient ``httpx.HTTPError``."""
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            resp = (
                await client.get(url, headers=headers)
                if headers is not None
                else await client.get(url)
            )
            resp.raise_for_status()
            return resp
        except httpx.HTTPError:
            if attempt + 1 >= attempts:
                raise
            delay = float(attempt + 1)
            await asyncio.sleep(delay)
    raise RuntimeError(f"Unreachable retry state downloading {url}")


def _parse_nifty200_csv(csv_text: str) -> list[dict[str, str]]:
    """Parse Nifty 200 constituent CSV into ``symbol``, ``company_name``, and ``isin`` dicts."""
    cleaned = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned))
    constituents: list[dict[str, str]] = []
    seen_isins: set[str] = set()

    for raw_row in reader:
        norm = {
            str(k).strip().lower(): str(v or "").strip()
            for k, v in raw_row.items()
            if k is not None
        }
        symbol = (norm.get("symbol") or "").upper()
        company_name = norm.get("company name") or norm.get("company_name") or ""
        series = (norm.get("series") or "").upper()
        isin = (norm.get("isin code") or norm.get("isin") or "").upper()

        if not symbol or series not in ("EQ", "") or not isin.startswith("INE"):
            continue
        if isin in seen_isins:
            continue
        seen_isins.add(isin)
        constituents.append(
            {
                "symbol": symbol,
                "company_name": company_name,
                "isin": isin,
            }
        )

    return constituents


def _parse_upstox_instruments(raw_bytes: bytes) -> dict[str, str]:
    """Decompress (if gzipped) and index Upstox NSE EQ instruments by ISIN."""
    isin_to_key, _ = _parse_upstox_instruments_with_meta(raw_bytes)
    return isin_to_key


def _parse_upstox_instruments_with_meta(
    raw_bytes: bytes,
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Parse Upstox NSE EQ instruments and retain symbol/status metadata by ISIN."""
    payload = gzip.decompress(raw_bytes) if raw_bytes[:2] == b"\x1f\x8b" else raw_bytes
    records: list[dict[str, Any]] = json.loads(payload.decode("utf-8"))

    isin_to_key: dict[str, str] = {}
    isin_meta: dict[str, dict[str, str]] = {}
    for item in records:
        if (
            item.get("segment") == "NSE_EQ"
            and item.get("instrument_type") == "EQ"
        ):
            isin = str(item.get("isin") or "").strip().upper()
            instrument_key = str(item.get("instrument_key") or "").strip()
            if isin and instrument_key:
                isin_to_key.setdefault(isin, instrument_key)
                isin_meta.setdefault(
                    isin,
                    {
                        "trading_symbol": str(
                            item.get("trading_symbol") or item.get("short_name") or ""
                        )
                        .strip()
                        .upper(),
                        "status": str(item.get("status") or "").strip().upper(),
                        "series": str(item.get("security_type") or item.get("series") or "")
                        .strip()
                        .upper(),
                    },
                )
    return isin_to_key, isin_meta


def _parse_groww_instruments(csv_text: str) -> dict[str, str]:
    """Parse Groww CSV master and index NSE CASH equity symbols by ISIN."""
    isin_to_symbol, _ = _parse_groww_instruments_with_meta(csv_text)
    return isin_to_symbol


def _parse_groww_instruments_with_meta(
    csv_text: str,
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Parse Groww CSV master and retain trading_symbol/status metadata by ISIN."""
    isin_to_symbol: dict[str, str] = {}
    isin_meta: dict[str, dict[str, str]] = {}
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
                isin_meta.setdefault(
                    isin,
                    {
                        "trading_symbol": str(row.get("trading_symbol") or "")
                        .strip()
                        .upper(),
                        "status": str(row.get("status") or "").strip().upper(),
                        "series": str(row.get("series") or "").strip().upper(),
                    },
                )
    return isin_to_symbol, isin_meta


def _detect_corporate_action_hint(
    row: dict[str, Any],
    upstox_key: str | None,
    groww_symbol: str | None,
    upstox_meta: dict[str, str],
    groww_meta: dict[str, str],
) -> tuple[str | None, bool]:
    """Return ``(freeze_reason, is_asm_gsm)`` if a corporate action or suspension is detected."""
    expected_sym = str(row.get("symbol") or "").strip().upper()

    for source, meta in (("Upstox", upstox_meta), ("Groww", groww_meta)):
        status = meta.get("status", "")
        if status in _SUSPENDED_STATUSES:
            return f"{source} status {status} (possible suspension/delisting)", False

        series = meta.get("series", "")
        if series in _SURVEILLANCE_SERIES:
            return f"{source} surveillance series {series} (ASM/GSM)", True

        broker_sym = meta.get("trading_symbol", "")
        if broker_sym.startswith("NSE-"):
            broker_sym = broker_sym[4:]
        if expected_sym and broker_sym and broker_sym != expected_sym:
            return (
                f"{source} symbol mismatch ({expected_sym} -> {broker_sym}; possible corporate action)",
                False,
            )

    had_prior_mapping = bool(row.get("upstox_key") or row.get("groww_symbol"))
    if had_prior_mapping and (not upstox_key or not groww_symbol):
        missing = "Upstox" if not upstox_key else "Groww"
        return (
            f"ISIN missing from active {missing} EQ master (possible corporate action/suspension)",
            False,
        )

    return None, False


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

    retries = 3 if owns_client else 1
    try:
        upstox_resp, groww_resp = await asyncio.gather(
            _download_with_retry(client, UPSTOX_INSTRUMENTS_URL, retries=retries),
            _download_with_retry(client, GROWW_INSTRUMENTS_URL, retries=retries),
        )
    finally:
        if owns_client:
            await client.aclose()

    upstox_map, upstox_meta_map = _parse_upstox_instruments_with_meta(
        upstox_resp.content
    )
    groww_map, groww_meta_map = _parse_groww_instruments_with_meta(groww_resp.text)
    logger.info(
        "Loaded instrument masters: upstox_eq=%d, groww_eq=%d",
        len(upstox_map),
        len(groww_map),
    )

    watchlist_resp = await asyncio.to_thread(
        lambda: sb.table("watchlist")
        .select("id, symbol, isin, upstox_key, groww_symbol, is_frozen")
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

        updates: dict[str, Any] = {}
        if upstox_key and upstox_key != row.get("upstox_key"):
            updates["upstox_key"] = upstox_key
        if groww_symbol and groww_symbol != row.get("groww_symbol"):
            updates["groww_symbol"] = groww_symbol

        freeze_reason, is_asm_gsm = _detect_corporate_action_hint(
            row=row,
            upstox_key=upstox_key,
            groww_symbol=groww_symbol,
            upstox_meta=upstox_meta_map.get(isin, {}),
            groww_meta=groww_meta_map.get(isin, {}),
        )
        if freeze_reason:
            logger.warning(
                "Corporate action / surveillance hint for %s (%s): %s",
                row.get("symbol"),
                isin,
                freeze_reason,
            )
            if not row.get("is_frozen"):
                updates["is_frozen"] = True
                updates["freeze_reason"] = freeze_reason
            if is_asm_gsm:
                updates["is_asm_gsm"] = True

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


async def _fetch_nifty200_constituents(
    client: httpx.AsyncClient, *, retries: int
) -> list[dict[str, str]]:
    """Fetch and parse Nifty 200 constituent CSV using primary then fallback NSE URLs."""
    last_exc: httpx.HTTPError | None = None
    for url in (NIFTY_200_CSV_URL, NIFTY_200_FALLBACK_URL):
        try:
            resp = await _download_with_retry(
                client, url, retries=retries, headers=_NIFTY_CSV_HEADERS
            )
            constituents = _parse_nifty200_csv(resp.text)
            if constituents:
                return constituents
            logger.warning("Nifty 200 CSV from %s parsed 0 EQ constituents.", url)
        except httpx.HTTPError as exc:
            last_exc = exc
            logger.warning("Failed downloading Nifty 200 CSV from %s: %s", url, exc)

    if last_exc is not None:
        raise last_exc
    return []


async def seed_nifty200_watchlist(
    supabase_client: Client | None = None,
    http_client: httpx.AsyncClient | None = None,
    *,
    preserve_existing_active: bool = True,
) -> dict[str, int]:
    """Download Nifty 200 constituents and broker masters, then bulk-upsert ``watchlist``."""
    sb = supabase_client if supabase_client is not None else get_supabase()
    owns_client = http_client is None
    client = (
        http_client
        if http_client is not None
        else httpx.AsyncClient(timeout=60.0, follow_redirects=True)
    )
    retries = 3 if owns_client else 1

    try:
        constituents, upstox_resp, groww_resp = await asyncio.gather(
            _fetch_nifty200_constituents(client, retries=retries),
            _download_with_retry(client, UPSTOX_INSTRUMENTS_URL, retries=retries),
            _download_with_retry(client, GROWW_INSTRUMENTS_URL, retries=retries),
        )
    finally:
        if owns_client:
            await client.aclose()

    upstox_map, upstox_meta_map = _parse_upstox_instruments_with_meta(
        upstox_resp.content
    )
    groww_map, groww_meta_map = _parse_groww_instruments_with_meta(groww_resp.text)

    existing_by_isin: dict[str, dict[str, Any]] = {}
    if preserve_existing_active:
        existing_resp = await asyncio.to_thread(
            lambda: sb.table("watchlist")
            .select(
                "isin, is_active, is_frozen, freeze_reason, is_asm_gsm, upstox_key, groww_symbol"
            )
            .execute()
        )
        for existing_row in existing_resp.data or []:
            ex_isin = str(existing_row.get("isin") or "").strip().upper()
            if ex_isin:
                existing_by_isin[ex_isin] = existing_row

    matched_upstox = 0
    matched_groww = 0
    upsert_rows: list[dict[str, Any]] = []

    for item in constituents:
        isin = item["isin"]
        symbol = item["symbol"]
        company_name = item["company_name"]

        upstox_key = upstox_map.get(isin)
        groww_symbol = groww_map.get(isin)
        if upstox_key:
            matched_upstox += 1
        if groww_symbol:
            matched_groww += 1

        existing = existing_by_isin.get(isin, {})
        row_ctx = {
            "symbol": symbol,
            "upstox_key": existing.get("upstox_key"),
            "groww_symbol": existing.get("groww_symbol"),
        }
        freeze_reason, is_asm_gsm = _detect_corporate_action_hint(
            row=row_ctx,
            upstox_key=upstox_key,
            groww_symbol=groww_symbol,
            upstox_meta=upstox_meta_map.get(isin, {}),
            groww_meta=groww_meta_map.get(isin, {}),
        )

        is_active = (
            bool(existing.get("is_active", True))
            if (preserve_existing_active and isin in existing_by_isin)
            else True
        )
        is_frozen = bool(existing.get("is_frozen", False))
        resolved_freeze_reason = existing.get("freeze_reason")
        row_is_asm_gsm = bool(existing.get("is_asm_gsm", False))

        if freeze_reason:
            logger.warning(
                "Corporate action / surveillance hint during seed for %s (%s): %s",
                symbol,
                isin,
                freeze_reason,
            )
            if not is_frozen:
                is_frozen = True
                resolved_freeze_reason = freeze_reason
            if is_asm_gsm:
                row_is_asm_gsm = True

        upsert_rows.append(
            {
                "symbol": symbol,
                "company_name": company_name or symbol,
                "isin": isin,
                "upstox_key": upstox_key,
                "groww_symbol": groww_symbol,
                "exchange": "NSE",
                "is_active": is_active,
                "is_nifty_200": True,
                "is_frozen": is_frozen,
                "freeze_reason": resolved_freeze_reason,
                "is_asm_gsm": row_is_asm_gsm,
            }
        )

    upserted = 0
    for idx in range(0, len(upsert_rows), 100):
        chunk = upsert_rows[idx : idx + 100]
        await asyncio.to_thread(
            lambda c=chunk: sb.table("watchlist")
            .upsert(c, on_conflict="isin")
            .execute()
        )
        upserted += len(chunk)

    counts = {
        "constituents": len(constituents),
        "matched_upstox": matched_upstox,
        "matched_groww": matched_groww,
        "upserted": upserted,
    }
    logger.info("Nifty 200 watchlist seed complete: %s", counts)
    return counts
