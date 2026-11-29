"""Deterministic intraday quant scanner with cooldown and indicator confirmation."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
from supabase import Client

try:
    import pandas_ta_classic as ta
except ImportError:  # pragma: no cover - optional fallback
    try:
        import pandas_ta as ta  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover - pure-pandas fallback
        ta = None  # type: ignore[assignment]

from app.broker.upstox_feed import NIFTY_50_KEY, UpstoxFeedManager
from app.db import IST, get_supabase
from app.models import Candle, ScannerTrigger, TradeSide, WatchlistItem

logger = logging.getLogger(__name__)

MIN_BARS_REQUIRED = 21


def _to_ist(dt: datetime) -> datetime:
    """Normalize a datetime to Asia/Kolkata timezone."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _compute_ema(series: pd.Series, length: int) -> float:
    """Compute EMA using pandas_ta_classic/pandas_ta with pure-pandas fallback."""
    if ta is not None:
        result = ta.ema(series, length=length)
        if result is not None and len(result) > 0 and pd.notna(result.iloc[-1]):
            return float(result.iloc[-1])
    return float(series.ewm(span=length, adjust=False).mean().iloc[-1])


def _compute_rsi(series: pd.Series, length: int = 14) -> float:
    """Compute RSI(14) using pandas_ta_classic/pandas_ta with Wilder RMA fallback."""
    if ta is not None:
        result = ta.rsi(series, length=length)
        if result is not None and len(result) > 0 and pd.notna(result.iloc[-1]):
            return float(result.iloc[-1])

    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()

    last_gain = float(avg_gain.iloc[-1])
    last_loss = float(avg_loss.iloc[-1])
    if pd.isna(last_gain) or pd.isna(last_loss):
        return 50.0
    if last_loss == 0.0:
        return 50.0 if last_gain == 0.0 else 100.0
    rs = last_gain / last_loss
    return float(100.0 - (100.0 / (1.0 + rs)))


def _compute_volume_ma(series: pd.Series, length: int = 20) -> float:
    """Compute volume simple moving average with pure-pandas fallback."""
    if ta is not None:
        result = ta.sma(series, length=length)
        if result is not None and len(result) > 0 and pd.notna(result.iloc[-1]):
            return float(result.iloc[-1])
    ma = series.rolling(window=length, min_periods=length).mean().iloc[-1]
    return float(ma) if pd.notna(ma) else 0.0


def _compute_session_vwap(df: pd.DataFrame, session_date: date) -> float:
    """Compute cumulative session VWAP for the given IST trading date."""
    session_df = df[df["session_date"] == session_date]
    if session_df.empty:
        session_df = df

    typical_price = (session_df["high"] + session_df["low"] + session_df["close"]) / 3.0
    total_volume = float(session_df["volume"].sum())
    if total_volume <= 0.0:
        return float(typical_price.mean())
    return float((typical_price * session_df["volume"]).sum() / total_volume)


class QuantScanner:
    """Evaluates closed 1-minute candles for high-momentum breakout setups."""

    def __init__(
        self,
        settings: Any,
        upstox_feed: UpstoxFeedManager,
        supabase_client: Client | None = None,
    ) -> None:
        self.settings = settings
        self.upstox_feed = upstox_feed
        self._supabase = supabase_client
        self._watchlist_by_key: dict[str, WatchlistItem] = {}
        self._last_triggered_at: dict[str, datetime] = {}
        self._cache_refresh_attempted: bool = False
        self._cache_refreshed_at: datetime | None = None
        self._manual_seeded: bool = False

    def _get_supabase(self) -> Client:
        return self._supabase if self._supabase is not None else get_supabase()

    def seed_watchlist(
        self, items: list[WatchlistItem], *, manual: bool = True
    ) -> None:
        """Populate the active watchlist lookup cache from in-memory items."""
        self._watchlist_by_key = {
            item.upstox_key.strip(): item
            for item in items
            if item.is_active and item.upstox_key and item.upstox_key.strip()
        }
        self._cache_refresh_attempted = True
        self._cache_refreshed_at = datetime.now()
        self._manual_seeded = manual

    async def refresh_watchlist_cache(self) -> None:
        """Load active watchlist rows from Supabase keyed by ``upstox_key``."""
        self._cache_refresh_attempted = True
        try:
            sb = self._get_supabase()
        except RuntimeError as exc:
            logger.warning("Cannot refresh watchlist cache: %s", exc)
            return

        try:
            res = await asyncio.to_thread(
                lambda: sb.table("watchlist")
                .select("*")
                .eq("is_active", True)
                .execute()
            )
        except Exception as exc:
            logger.warning("Failed to fetch active watchlist from Supabase: %s", exc)
            return

        items: list[WatchlistItem] = []
        for row in res.data or []:
            if not isinstance(row, dict):
                continue
            try:
                items.append(WatchlistItem.model_validate(row))
            except Exception as exc:
                logger.debug("Skipping invalid watchlist row %s: %s", row, exc)

        self.seed_watchlist(items, manual=False)
        logger.info(
            "QuantScanner watchlist cache refreshed (%d active keys).",
            len(self._watchlist_by_key),
        )

    async def _resolve_watchlist_item(self, upstox_key: str) -> WatchlistItem | None:
        """Resolve an active watchlist item or controlled NSE_EQ fallback if unseeded."""
        if not upstox_key or upstox_key == NIFTY_50_KEY or upstox_key.startswith("NSE_INDEX|"):
            return None

        cache_stale = (
            self._cache_refreshed_at is None
            or (datetime.now() - self._cache_refreshed_at) >= timedelta(minutes=5)
        )
        if not self._manual_seeded and (not self._cache_refresh_attempted or cache_stale):
            await self.refresh_watchlist_cache()

        item = self._watchlist_by_key.get(upstox_key)
        if item is not None:
            return item if item.is_active else None

        # When watchlist is populated, ignore keys not present as active.
        if self._watchlist_by_key:
            return None

        # Empty-cache fallback for standalone/mock NSE_EQ testing.
        if upstox_key.startswith("NSE_EQ|"):
            suffix = upstox_key.split("|", 1)[1].strip()
            if suffix:
                return WatchlistItem(
                    id=f"fallback-{suffix}",
                    symbol=suffix,
                    isin=suffix if suffix.startswith("INE") else f"UNKNOWN-{suffix}",
                    upstox_key=upstox_key,
                    groww_symbol=None,
                    is_active=True,
                )
        return None

    def _is_in_cooldown(self, upstox_key: str, candle_ts: datetime) -> bool:
        last_ts = self._last_triggered_at.get(upstox_key)
        if last_ts is None:
            return False
        cooldown_minutes = int(getattr(self.settings, "cooldown_minutes", 15) or 15)
        elapsed = candle_ts - _to_ist(last_ts)
        return elapsed < timedelta(minutes=cooldown_minutes)

    def _collect_candles(self, upstox_key: str, candle: Candle, candle_ts: datetime) -> list[Candle]:
        candles = list(self.upstox_feed.get_candles(upstox_key, interval="1m", limit=120))
        normalized_tail = candle.model_copy(update={"timestamp": candle_ts})

        if not candles:
            return [normalized_tail]

        last_ts = _to_ist(candles[-1].timestamp)
        if candle_ts > last_ts:
            candles.append(normalized_tail)
        elif candle_ts == last_ts:
            candles[-1] = normalized_tail
        return candles

    async def on_candle_closed(
        self, upstox_key: str, candle: Candle
    ) -> ScannerTrigger | None:
        """Evaluate indicators on a newly closed 1-minute candle and emit a trigger."""
        item = await self._resolve_watchlist_item(upstox_key)
        if item is None:
            return None

        candle_ts = _to_ist(candle.timestamp)
        if self._is_in_cooldown(upstox_key, candle_ts):
            return None

        candles = self._collect_candles(upstox_key, candle, candle_ts)
        if len(candles) < MIN_BARS_REQUIRED:
            return None

        frame = pd.DataFrame(
            [
                {
                    "timestamp": _to_ist(c.timestamp),
                    "session_date": _to_ist(c.timestamp).date(),
                    "open": float(c.open),
                    "high": float(c.high),
                    "low": float(c.low),
                    "close": float(c.close),
                    "volume": float(max(0, int(c.volume))),
                }
                for c in candles
            ]
        )

        vwap = _compute_session_vwap(frame, candle_ts.date())
        ema_9 = _compute_ema(frame["close"], length=9)
        ema_21 = _compute_ema(frame["close"], length=21)
        rsi_14 = _compute_rsi(frame["close"], length=14)
        volume_ma_20 = _compute_volume_ma(frame["volume"], length=20)

        if volume_ma_20 <= 0.0:
            return None

        latest = candles[-1]
        close_price = float(latest.close)
        open_price = float(latest.open)
        latest_volume = max(0, int(latest.volume))
        volume_ratio = latest_volume / volume_ma_20

        if latest_volume < 1.5 * volume_ma_20:
            return None

        prior_5_bars = candles[-6:-1]
        prior_5_bar_high = max(float(bar.high) for bar in prior_5_bars)
        prior_5_bar_low = min(float(bar.low) for bar in prior_5_bars)

        side_bias: TradeSide | None = None
        reasons: list[str] = []

        is_buy = (
            close_price > vwap
            and ema_9 > ema_21
            and 55.0 <= rsi_14 <= 78.0
            and (close_price > open_price or close_price > prior_5_bar_high)
        )
        is_sell = (
            close_price < vwap
            and ema_9 < ema_21
            and 22.0 <= rsi_14 <= 45.0
            and (close_price < open_price or close_price < prior_5_bar_low)
        )

        if is_buy:
            side_bias = "BUY"
            reasons = [
                f"Close above VWAP ({close_price:.2f} > {vwap:.2f})",
                f"EMA9 > EMA21 bullish alignment ({ema_9:.2f} > {ema_21:.2f})",
                f"Volume spike {volume_ratio:.2f}x 20-period MA",
                f"RSI(14)={rsi_14:.1f} in bullish momentum zone",
            ]
            if close_price > prior_5_bar_high:
                reasons.append(f"Breakout above prior 5-bar high ({prior_5_bar_high:.2f})")
            else:
                reasons.append("Bullish candle close above open")
        elif is_sell:
            side_bias = "SELL"
            reasons = [
                f"Close below VWAP ({close_price:.2f} < {vwap:.2f})",
                f"EMA9 < EMA21 bearish alignment ({ema_9:.2f} < {ema_21:.2f})",
                f"Volume spike {volume_ratio:.2f}x 20-period MA",
                f"RSI(14)={rsi_14:.1f} in bearish momentum zone",
            ]
            if close_price < prior_5_bar_low:
                reasons.append(f"Breakdown below prior 5-bar low ({prior_5_bar_low:.2f})")
            else:
                reasons.append("Bearish candle close below open")
        else:
            return None

        self._last_triggered_at[upstox_key] = candle_ts

        return ScannerTrigger(
            symbol=item.symbol,
            isin=item.isin,
            upstox_key=upstox_key,
            groww_symbol=item.groww_symbol,
            side_bias=side_bias,
            trigger_price=round(close_price, 2),
            vwap=round(vwap, 2),
            ema_9=round(ema_9, 2),
            ema_21=round(ema_21, 2),
            rsi_14=round(rsi_14, 2),
            volume=latest_volume,
            volume_ma_20=round(volume_ma_20, 2),
            volume_ratio=round(volume_ratio, 2),
            triggered_at=candle_ts,
            reasons=reasons,
        )
