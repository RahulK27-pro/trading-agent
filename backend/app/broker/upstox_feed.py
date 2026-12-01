"""Upstox WebSocket v3 live feed, 1m/5m candle builder, and v3/v2 REST market data client."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Literal
from urllib.parse import quote

import httpx

try:
    import upstox_client
except ImportError:  # pragma: no cover - optional in environments without SDK
    upstox_client = None  # type: ignore[assignment]

from app.db import IST, now_ist
from app.models import Candle, DailyStockStats

logger = logging.getLogger(__name__)

NIFTY_50_KEY = "NSE_INDEX|Nifty 50"
UPSTOX_API_BASE = "https://api.upstox.com"
LTP_CACHE_FRESH_SECONDS = 15.0

CandleCallback = Callable[[str, Candle], Awaitable[None]]

_INTERVAL_MAP: dict[str, tuple[str, str]] = {
    "1minute": ("minutes", "1"),
    "5minute": ("minutes", "5"),
    "15minute": ("minutes", "15"),
    "day": ("days", "1"),
}


@dataclass
class _BarAccumulator:
    """Mutable OHLCV accumulator for the currently open candle bucket."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int = 0

    def to_candle(self) -> Candle:
        return Candle(
            timestamp=self.timestamp,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
        )


def _to_ist(dt: datetime) -> datetime:
    """Normalize a datetime to Asia/Kolkata timezone."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _parse_epoch_ms(raw_ts: Any, fallback: datetime) -> datetime:
    """Convert millisecond epoch string/number to IST datetime."""
    if raw_ts is None or raw_ts == "":
        return fallback
    try:
        ms = int(float(raw_ts))
        return datetime.fromtimestamp(ms / 1000.0, tz=IST)
    except (TypeError, ValueError, OSError):
        return fallback


def _extract_vtt(market_ff: dict[str, Any]) -> int:
    """Extract cumulative volume traded today from Upstox v3 feed dict."""
    vtt = market_ff.get("vtt")
    if vtt is not None:
        try:
            return max(0, int(float(vtt)))
        except (TypeError, ValueError):
            pass

    ohlc_list = (market_ff.get("marketOHLC") or {}).get("ohlc") or []
    for entry in ohlc_list:
        if isinstance(entry, dict) and entry.get("interval") == "1d":
            vol = entry.get("vol")
            if vol is not None:
                try:
                    return max(0, int(float(vol)))
                except (TypeError, ValueError):
                    pass
    return 0


def _to_float(value: Any, default: float = 0.0) -> float:
    """Safely coerce a numeric payload field to float."""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


async def _get_with_transport_retry(
    client: httpx.AsyncClient, url: str, headers: dict[str, str]
) -> httpx.Response:
    """Execute GET with one 0.5s retry on transient ``httpx.TransportError``."""
    for attempt in range(2):
        try:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            return resp
        except httpx.TransportError:
            if attempt == 0:
                await asyncio.sleep(0.5)
                continue
            raise
    raise RuntimeError(f"Unreachable retry state for {url}")


def _parse_raw_candles(raw_candles: list[list[Any]]) -> list[Candle]:
    """Convert Upstox REST candle arrays into validated Candle models."""
    parsed: list[Candle] = []
    for row in raw_candles:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            ts = _to_ist(datetime.fromisoformat(str(row[0])))
            parsed.append(
                Candle(
                    timestamp=ts,
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=max(0, int(float(row[5] or 0))),
                )
            )
        except (TypeError, ValueError):
            continue
    return parsed


def _compute_sma(values: list[float], period: int) -> float:
    """Compute simple moving average over the trailing ``period`` samples."""
    if not values:
        return 0.0
    window = values[-period:]
    return sum(window) / len(window)


def _compute_ema(values: list[float], period: int) -> float:
    """Compute exponential moving average using standard smoothing factor 2/(N+1)."""
    if not values or period <= 0:
        return 0.0
    alpha = 2.0 / (period + 1)
    if len(values) >= period:
        ema = sum(values[:period]) / period
        tail = values[period:]
    else:
        ema = values[0]
        tail = values[1:]
    for price in tail:
        ema = price * alpha + ema * (1.0 - alpha)
    return ema


def _compute_atr(candles: list[Candle], period: int = 14) -> float:
    """Compute Wilder's Average True Range over daily OHLC candles."""
    if not candles:
        return 0.0
    true_ranges: list[float] = []
    for idx, bar in enumerate(candles):
        if idx == 0:
            tr = bar.high - bar.low
        else:
            prev_close = candles[idx - 1].close
            tr = max(
                bar.high - bar.low,
                abs(bar.high - prev_close),
                abs(bar.low - prev_close),
            )
        true_ranges.append(max(0.0, float(tr)))

    if len(true_ranges) < period:
        return sum(true_ranges) / len(true_ranges)

    atr = sum(true_ranges[:period]) / period
    for tr in true_ranges[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def _compute_rsi(closes: list[float], period: int = 2) -> float:
    """Compute Wilder's RSI(period) from a series of closing prices."""
    if len(closes) <= period:
        return 50.0
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_gain = sum(max(d, 0.0) for d in deltas[:period]) / period
    avg_loss = sum(max(-d, 0.0) for d in deltas[:period]) / period

    for d in deltas[period:]:
        gain = max(d, 0.0)
        loss = max(-d, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period

    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


class UpstoxFeedManager:
    """Manages Upstox WebSocket v3 streaming, OHLCV aggregation, and REST queries."""

    def __init__(self, settings: Any, max_candles: int = 300) -> None:
        self.settings = settings
        self._max_candles = max_candles
        self._candles_1m: dict[str, deque[Candle]] = {}
        self._candles_5m: dict[str, deque[Candle]] = {}
        self._open_1m: dict[str, _BarAccumulator] = {}
        self._open_5m: dict[str, _BarAccumulator] = {}
        self._last_volume_total: dict[str, int] = {}
        self._latest_ltp: dict[str, float] = {}
        self._latest_ltp_ts: dict[str, datetime] = {}
        self._daily_stats: dict[str, DailyStockStats] = {}
        self._daily_candles: dict[str, list[Candle]] = {}
        self._nifty_ema_50: float | None = None
        self._session_open_price: dict[str, float] = {}
        self._session_volume: dict[str, int] = {}
        self._session_date: dict[str, date] = {}
        self._opening_range: dict[str, tuple[float, float]] = {}
        self._callbacks: list[CandleCallback] = []
        self._connected: bool = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._streamer: Any = None
        self._streamer_thread: threading.Thread | None = None

    @property
    def is_connected(self) -> bool:
        """Whether the Upstox WebSocket feed is currently connected."""
        return self._connected

    def register_candle_callback(self, cb: CandleCallback) -> None:
        """Register an async callback invoked whenever a 1-minute candle closes."""
        if cb not in self._callbacks:
            self._callbacks.append(cb)

    async def start(self, instrument_keys: list[str]) -> None:
        """Connect Upstox MarketDataStreamerV3 in a background thread for the given keys."""
        if self._streamer is not None:
            await self.stop()

        self._loop = asyncio.get_running_loop()

        token = str(getattr(self.settings, "upstox_analytics_token", "") or "").strip()
        if not token:
            logger.warning(
                "Upstox analytics token is empty; skipping WebSocket v3 startup."
            )
            self._connected = False
            return

        if upstox_client is None:
            logger.warning(
                "upstox_client SDK not available; skipping WebSocket v3 startup."
            )
            self._connected = False
            return

        keys = list(
            dict.fromkeys(
                [k.strip() for k in [*instrument_keys, NIFTY_50_KEY] if k and k.strip()]
            )
        )

        try:
            config = upstox_client.Configuration()
            config.access_token = token
            api_client = upstox_client.ApiClient(config)
            streamer = upstox_client.MarketDataStreamerV3(api_client, keys, "full")

            if hasattr(streamer, "auto_reconnect"):
                try:
                    streamer.auto_reconnect(True, 5, 10)
                except TypeError:
                    streamer.auto_reconnect(True)

            streamer.on("open", self._on_ws_open)
            streamer.on("message", self._on_ws_message)
            streamer.on("error", self._on_ws_error)
            streamer.on("close", self._on_ws_close)

            self._streamer = streamer

            def _run_connect() -> None:
                try:
                    streamer.connect()
                except Exception as exc:  # pragma: no cover - SDK runtime guard
                    logger.warning("Upstox WebSocket v3 connect failed: %s", exc)
                    self._connected = False

            self._streamer_thread = threading.Thread(
                target=_run_connect,
                name="upstox-ws-v3",
                daemon=True,
            )
            self._streamer_thread.start()
            logger.info(
                "Started Upstox WebSocket v3 streamer for %d instruments.", len(keys)
            )
        except Exception as exc:
            logger.warning("Failed to initialize Upstox WebSocket v3: %s", exc)
            self._streamer = None
            self._connected = False

    async def stop(self) -> None:
        """Disconnect the Upstox WebSocket streamer cleanly."""
        self._connected = False
        streamer = self._streamer
        self._streamer = None
        if streamer is not None:
            try:
                await asyncio.to_thread(streamer.disconnect)
                logger.info("Upstox WebSocket v3 disconnected.")
            except Exception as exc:
                logger.warning("Error disconnecting Upstox WebSocket v3: %s", exc)

    def _on_ws_open(self, *_args: Any) -> None:
        self._connected = True
        logger.info("Upstox WebSocket v3 connected.")

    def _on_ws_close(self, *_args: Any) -> None:
        self._connected = False
        logger.info("Upstox WebSocket v3 closed.")

    def _on_ws_error(self, error: Any = None, *_args: Any) -> None:
        logger.warning("Upstox WebSocket v3 error: %s", error)

    def _on_ws_message(self, message: Any, *_args: Any) -> None:
        """Decode incoming Upstox v3 feed dict and bridge ticks to the asyncio loop."""
        if isinstance(message, str):
            try:
                message = json.loads(message)
            except json.JSONDecodeError:
                return

        if not isinstance(message, dict):
            return

        feeds = message.get("feeds")
        if not isinstance(feeds, dict):
            return

        fallback_ts = _parse_epoch_ms(message.get("currentTs"), now_ist())
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        for instrument_key, feed_data in feeds.items():
            if not isinstance(feed_data, dict):
                continue
            full_feed = feed_data.get("fullFeed") or {}
            market_ff = (
                full_feed.get("marketFF")
                or full_feed.get("indexFF")
                or {}
            )
            ltpc = market_ff.get("ltpc") or feed_data.get("ltpc") or {}
            raw_ltp = ltpc.get("ltp")
            if raw_ltp is None:
                continue
            try:
                ltp = float(raw_ltp)
            except (TypeError, ValueError):
                continue
            if ltp <= 0:
                continue

            volume_total = _extract_vtt(market_ff)
            tick_ts = _parse_epoch_ms(ltpc.get("ltt"), fallback_ts)
            asyncio.run_coroutine_threadsafe(
                self.process_tick(instrument_key, ltp, volume_total, tick_ts),
                loop,
            )

    def _update_bar(
        self,
        open_bars: dict[str, _BarAccumulator],
        closed_deques: dict[str, deque[Candle]],
        upstox_key: str,
        bucket_ts: datetime,
        open_price: float,
        high_price: float,
        low_price: float,
        close_price: float,
        volume_delta: int,
    ) -> Candle | None:
        """Update an open OHLCV bucket or roll over and finalize the previous bar."""
        bar = open_bars.get(upstox_key)
        if bar is None:
            open_bars[upstox_key] = _BarAccumulator(
                timestamp=bucket_ts,
                open=open_price,
                high=high_price,
                low=low_price,
                close=close_price,
                volume=volume_delta,
            )
            return None

        if bucket_ts == bar.timestamp:
            bar.high = max(bar.high, high_price)
            bar.low = min(bar.low, low_price)
            bar.close = close_price
            bar.volume += volume_delta
            return None

        if bucket_ts > bar.timestamp:
            closed = bar.to_candle()
            buf = closed_deques.setdefault(
                upstox_key, deque(maxlen=self._max_candles)
            )
            buf.append(closed)
            open_bars[upstox_key] = _BarAccumulator(
                timestamp=bucket_ts,
                open=open_price,
                high=high_price,
                low=low_price,
                close=close_price,
                volume=volume_delta,
            )
            return closed

        return None

    async def _dispatch_callbacks(self, upstox_key: str, candle: Candle) -> None:
        """Invoke all registered candle callbacks with exception isolation."""
        for cb in list(self._callbacks):
            try:
                await cb(upstox_key, candle)
            except Exception as exc:
                logger.exception(
                    "Candle callback failed for %s at %s: %s",
                    upstox_key,
                    candle.timestamp.isoformat(),
                    exc,
                )

    def _roll_session_if_new_day(self, upstox_key: str, session_date: date) -> None:
        """Reset intraday session trackers when a key transitions to a new IST date."""
        prev_date = self._session_date.get(upstox_key)
        if prev_date is not None and prev_date != session_date:
            self._session_open_price.pop(upstox_key, None)
            self._session_volume.pop(upstox_key, None)
            self._opening_range.pop(upstox_key, None)
            self._last_volume_total.pop(upstox_key, None)
        self._session_date[upstox_key] = session_date

    def _update_session_metrics(
        self,
        upstox_key: str,
        ts_ist: datetime,
        open_price: float,
        high_price: float,
        low_price: float,
        close_price: float,
        volume_delta: int,
    ) -> None:
        """Track session open, cumulative volume, ORH/ORL (09:15-09:30), and stats LTP."""
        self._session_open_price.setdefault(upstox_key, open_price)
        if volume_delta > 0:
            self._session_volume[upstox_key] = (
                self._session_volume.get(upstox_key, 0) + volume_delta
            )

        tick_t = ts_ist.time()
        if time(9, 15) <= tick_t < time(9, 30):
            existing = self._opening_range.get(upstox_key)
            if existing is None:
                self._opening_range[upstox_key] = (high_price, low_price)
            else:
                self._opening_range[upstox_key] = (
                    max(existing[0], high_price),
                    min(existing[1], low_price),
                )

        stats = self._daily_stats.get(upstox_key)
        if stats is not None:
            stats.ltp = close_price

    async def process_tick(
        self,
        upstox_key: str,
        ltp: float,
        volume_total: int,
        tick_ts: datetime,
    ) -> None:
        """Aggregate a live tick into 1m and 5m OHLCV candles and emit closed 1m bars."""
        ts_ist = _to_ist(tick_ts)
        price = float(ltp)
        self._roll_session_if_new_day(upstox_key, ts_ist.date())
        self._latest_ltp[upstox_key] = price
        self._latest_ltp_ts[upstox_key] = ts_ist

        prev_vol = self._last_volume_total.get(upstox_key)
        raw_vol = max(0, int(volume_total))
        if prev_vol is None:
            vol_delta = raw_vol
        elif raw_vol >= prev_vol:
            vol_delta = raw_vol - prev_vol
        else:
            vol_delta = raw_vol
        self._last_volume_total[upstox_key] = raw_vol

        self._update_session_metrics(
            upstox_key, ts_ist, price, price, price, price, vol_delta
        )

        bucket_1m = ts_ist.replace(second=0, microsecond=0)
        bucket_5m = ts_ist.replace(
            minute=(ts_ist.minute // 5) * 5, second=0, microsecond=0
        )

        self._update_bar(
            self._open_5m,
            self._candles_5m,
            upstox_key,
            bucket_5m,
            price,
            price,
            price,
            price,
            vol_delta,
        )
        closed_1m = self._update_bar(
            self._open_1m,
            self._candles_1m,
            upstox_key,
            bucket_1m,
            price,
            price,
            price,
            price,
            vol_delta,
        )

        if closed_1m is not None:
            await self._dispatch_callbacks(upstox_key, closed_1m)

    async def inject_closed_candle(self, upstox_key: str, candle: Candle) -> None:
        """Inject a closed 1m candle directly (for mock/E2E testing) and fire callbacks."""
        ts_ist = _to_ist(candle.timestamp)
        normalized = candle.model_copy(update={"timestamp": ts_ist})
        self._roll_session_if_new_day(upstox_key, ts_ist.date())

        buf_1m = self._candles_1m.setdefault(
            upstox_key, deque(maxlen=self._max_candles)
        )
        buf_1m.append(normalized)

        bucket_5m = ts_ist.replace(
            minute=(ts_ist.minute // 5) * 5, second=0, microsecond=0
        )
        self._update_bar(
            self._open_5m,
            self._candles_5m,
            upstox_key,
            bucket_5m,
            normalized.open,
            normalized.high,
            normalized.low,
            normalized.close,
            normalized.volume,
        )

        self._latest_ltp[upstox_key] = float(normalized.close)
        self._latest_ltp_ts[upstox_key] = now_ist()
        self._update_session_metrics(
            upstox_key,
            ts_ist,
            float(normalized.open),
            float(normalized.high),
            float(normalized.low),
            float(normalized.close),
            max(0, int(normalized.volume)),
        )

        await self._dispatch_callbacks(upstox_key, normalized)

    def get_candles(
        self,
        upstox_key: str,
        interval: Literal["1m", "5m"] = "1m",
        limit: int = 100,
    ) -> list[Candle]:
        """Return up to ``limit`` most recent closed candles for ``upstox_key``."""
        if limit <= 0:
            return []
        store = self._candles_1m if interval == "1m" else self._candles_5m
        buf = store.get(upstox_key)
        if not buf:
            return []
        return list(buf)[-limit:]

    async def fetch_historical_candles(
        self,
        upstox_key: str,
        interval: Literal["1minute", "5minute", "15minute", "day"] = "5minute",
        count: int = 30,
        client: httpx.AsyncClient | None = None,
    ) -> list[Candle]:
        """Fetch historical OHLCV candles from Upstox v3 REST API, sorted ascending."""
        if count <= 0:
            return []

        token = str(getattr(self.settings, "upstox_analytics_token", "") or "").strip()
        if not token:
            logger.warning(
                "Upstox analytics token missing; cannot fetch historical candles for %s.",
                upstox_key,
            )
            return []

        if client is not None:
            return await self._fetch_historical_candles_with_client(
                client, token, upstox_key, interval, count
            )

        async with httpx.AsyncClient(timeout=20.0) as local_client:
            return await self._fetch_historical_candles_with_client(
                local_client, token, upstox_key, interval, count
            )

    async def _fetch_historical_candles_with_client(
        self,
        client: httpx.AsyncClient,
        token: str,
        upstox_key: str,
        interval: Literal["1minute", "5minute", "15minute", "day"],
        count: int,
    ) -> list[Candle]:
        """Fetch historical candles using the supplied ``httpx.AsyncClient``."""
        unit, num = _INTERVAL_MAP[interval]
        encoded_key = quote(upstox_key, safe="")
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

        candles_by_ts: dict[datetime, Candle] = {}

        if interval != "day":
            intraday_url = (
                f"{UPSTOX_API_BASE}/v3/historical-candle/intraday/"
                f"{encoded_key}/{unit}/{num}"
            )
            try:
                resp = await _get_with_transport_retry(client, intraday_url, headers)
                raw = (resp.json().get("data") or {}).get("candles") or []
                for c in _parse_raw_candles(raw):
                    candles_by_ts[c.timestamp] = c
            except Exception as exc:
                logger.debug(
                    "Intraday historical fetch failed for %s (%s): %s",
                    upstox_key,
                    interval,
                    exc,
                )

        if interval == "day" or len(candles_by_ts) < count:
            to_date = now_ist().date()
            lookback_days = (
                max(60, count * 2) if interval == "day" else max(7, count // 15)
            )
            from_date = to_date - timedelta(days=lookback_days)
            hist_url = (
                f"{UPSTOX_API_BASE}/v3/historical-candle/"
                f"{encoded_key}/{unit}/{num}/{to_date.isoformat()}/{from_date.isoformat()}"
            )
            try:
                resp = await _get_with_transport_retry(client, hist_url, headers)
                raw = (resp.json().get("data") or {}).get("candles") or []
                for c in _parse_raw_candles(raw):
                    candles_by_ts.setdefault(c.timestamp, c)
            except Exception as exc:
                logger.warning(
                    "Historical candle fetch failed for %s (%s): %s",
                    upstox_key,
                    interval,
                    exc,
                )

        ordered = sorted(candles_by_ts.values(), key=lambda c: c.timestamp)
        return ordered[-count:]

    async def get_ltp(self, upstox_key: str) -> float:
        """Return fresh WebSocket LTP if connected, otherwise query Upstox v2 LTP REST API."""
        cached_ltp = self._latest_ltp.get(upstox_key)
        cached_ts = self._latest_ltp_ts.get(upstox_key)
        if (
            self._connected
            and cached_ltp is not None
            and cached_ts is not None
            and (now_ist() - cached_ts).total_seconds() <= LTP_CACHE_FRESH_SECONDS
        ):
            return cached_ltp

        token = str(getattr(self.settings, "upstox_analytics_token", "") or "").strip()
        if not token:
            if cached_ltp is not None:
                return cached_ltp
            raise RuntimeError(
                f"Cannot resolve LTP for {upstox_key}: Upstox token not configured and no cached tick."
            )

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{UPSTOX_API_BASE}/v2/market-quote/ltp",
                params={"instrument_key": upstox_key},
                headers=headers,
            )
            resp.raise_for_status()
            payload = resp.json()

        data = payload.get("data") or {}
        entry: dict[str, Any] | None = data.get(upstox_key)
        if entry is None:
            for item in data.values():
                if isinstance(item, dict) and item.get("instrument_token") == upstox_key:
                    entry = item
                    break
        if entry is None and data:
            first_val = next(iter(data.values()))
            if isinstance(first_val, dict):
                entry = first_val

        if not entry or entry.get("last_price") is None:
            raise RuntimeError(f"LTP missing in Upstox response for {upstox_key}")

        ltp = float(entry["last_price"])
        self._latest_ltp[upstox_key] = ltp
        self._latest_ltp_ts[upstox_key] = now_ist()
        return ltp

    def seed_daily_stats(self, upstox_key: str, stats: DailyStockStats) -> None:
        """Seed pre-computed daily indicators for a symbol (useful for tests/warmups)."""
        self._daily_stats[upstox_key] = stats

    def get_daily_stats(self, upstox_key: str) -> DailyStockStats | None:
        """Return cached daily indicators for ``upstox_key``, if available."""
        return self._daily_stats.get(upstox_key)

    @staticmethod
    def _build_daily_stats(
        symbol: str,
        upstox_key: str,
        candles: list[Candle],
        live_ltp: float | None = None,
    ) -> DailyStockStats:
        """Compute DailyStockStats from ascending daily OHLCV candles."""
        closes = [float(c.close) for c in candles]
        prev_close = closes[-1]
        ltp = live_ltp if (live_ltp is not None and live_ltp > 0) else prev_close

        recent_20 = candles[-20:]
        adr_pct_samples = [
            ((float(c.high) - float(c.low)) / float(c.close)) * 100.0
            for c in recent_20
            if c.close > 0
        ]
        adr_pct = (
            sum(adr_pct_samples) / len(adr_pct_samples) if adr_pct_samples else 0.0
        )
        adr_points = (
            sum(float(c.high) - float(c.low) for c in recent_20) / len(recent_20)
            if recent_20
            else 0.0
        )
        atr_14 = _compute_atr(candles, period=14)
        avg_vol_20 = (
            int(round(sum(int(c.volume) for c in recent_20) / len(recent_20)))
            if recent_20
            else 0
        )

        sma_5 = _compute_sma(closes, 5)
        sma_10 = _compute_sma(closes, 10)
        sma_20 = _compute_sma(closes, 20)
        ema_20 = _compute_ema(closes, 20)
        sma_50 = _compute_sma(closes, 50)
        sma_150 = _compute_sma(closes, 150)
        sma_200 = _compute_sma(closes, 200)
        high_52w = max((float(c.high) for c in candles[-252:]), default=0.0)
        rsi_2 = _compute_rsi(closes, period=2)

        return DailyStockStats(
            symbol=symbol,
            upstox_key=upstox_key,
            ltp=round(ltp, 2),
            prev_close=round(prev_close, 2),
            adr_pct=round(adr_pct, 4),
            adr_points=round(adr_points, 4),
            atr_14=round(atr_14, 4),
            avg_daily_volume_20=avg_vol_20,
            sma_5=round(sma_5, 4),
            sma_10=round(sma_10, 4),
            sma_20=round(sma_20, 4),
            ema_20=round(ema_20, 4),
            sma_50=round(sma_50, 4),
            sma_150=round(sma_150, 4),
            sma_200=round(sma_200, 4),
            high_52w=round(high_52w, 2),
            rsi_2=round(rsi_2, 2),
            above_50_dma=bool(sma_50 > 0 and ltp > sma_50),
            above_200_dma=bool(sma_200 > 0 and ltp > sma_200),
            computed_at=now_ist(),
        )

    async def refresh_daily_stats(
        self, symbols_by_key: dict[str, str]
    ) -> dict[str, DailyStockStats]:
        """Fetch 250 daily candles per watchlist key + Nifty 50 and cache daily indicators."""
        targets: dict[str, str] = {
            k.strip(): str(sym or k).strip()
            for k, sym in symbols_by_key.items()
            if k and k.strip()
        }
        targets.setdefault(NIFTY_50_KEY, "NIFTY50")

        semaphore = asyncio.Semaphore(5)
        refreshed: dict[str, DailyStockStats] = {}
        accepts_client = (
            "client" in inspect.signature(self.fetch_historical_candles).parameters
        )

        async with httpx.AsyncClient(timeout=20.0) as shared_client:

            async def _load_one(key: str, symbol: str) -> None:
                async with semaphore:
                    candles: list[Candle] = []
                    for attempt in range(2):
                        try:
                            if accepts_client:
                                candles = await self.fetch_historical_candles(
                                    key,
                                    interval="day",
                                    count=250,
                                    client=shared_client,
                                )
                            else:
                                candles = await self.fetch_historical_candles(
                                    key,
                                    interval="day",
                                    count=250,
                                )
                            break
                        except httpx.TransportError as exc:
                            if attempt == 0:
                                await asyncio.sleep(0.5)
                                continue
                            logger.warning(
                                "Failed fetching daily candles for %s (%s) after retry: %s",
                                symbol,
                                key,
                                exc,
                            )
                            return
                        except Exception as exc:
                            logger.warning(
                                "Failed fetching daily candles for %s (%s): %s",
                                symbol,
                                key,
                                exc,
                            )
                            return

                    if not candles:
                        logger.debug("No daily candles returned for %s (%s).", symbol, key)
                        return

                    ordered = sorted(candles, key=lambda c: c.timestamp)
                    self._daily_candles[key] = ordered
                    stats = self._build_daily_stats(
                        symbol=symbol,
                        upstox_key=key,
                        candles=ordered,
                        live_ltp=self._latest_ltp.get(key),
                    )
                    self._daily_stats[key] = stats
                    refreshed[key] = stats

                    if key == NIFTY_50_KEY:
                        self._nifty_ema_50 = _compute_ema(
                            [float(c.close) for c in ordered], 50
                        )

            await asyncio.gather(
                *(_load_one(key, symbol) for key, symbol in targets.items())
            )
        return refreshed

    async def fetch_batch_quotes(
        self,
        instrument_keys: list[str],
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch Upstox v2 full market quotes in chunks, keyed by normalized ``instrument_token``."""
        keys = list(dict.fromkeys(k.strip() for k in instrument_keys if k and k.strip()))
        if not keys:
            return {}

        token = str(getattr(self.settings, "upstox_analytics_token", "") or "").strip()
        if not token:
            logger.warning("Upstox analytics token missing; skipping batch quote fetch.")
            return {}

        chunk_size = max(
            1,
            min(500, int(getattr(self.settings, "screener_quote_chunk_size", 100) or 100)),
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        quotes: dict[str, dict[str, Any]] = {}

        async def _fetch_with(http_client: httpx.AsyncClient) -> None:
            for idx in range(0, len(keys), chunk_size):
                chunk = keys[idx : idx + chunk_size]
                payload: dict[str, Any] | None = None
                for attempt in range(2):
                    try:
                        resp = await http_client.get(
                            f"{UPSTOX_API_BASE}/v2/market-quote/quotes",
                            params={"instrument_key": ",".join(chunk)},
                            headers=headers,
                        )
                        resp.raise_for_status()
                        payload = resp.json()
                        break
                    except httpx.TransportError as exc:
                        if attempt == 0:
                            await asyncio.sleep(0.5)
                            continue
                        logger.warning(
                            "Batch quote fetch failed for chunk %d-%d: %r",
                            idx,
                            idx + len(chunk),
                            exc,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Batch quote fetch failed for chunk %d-%d: %r",
                            idx,
                            idx + len(chunk),
                            exc,
                        )
                        break

                if not isinstance(payload, dict):
                    continue

                data = payload.get("data") or {}
                if not isinstance(data, dict):
                    continue
                for raw_key, entry in data.items():
                    if not isinstance(entry, dict):
                        continue
                    norm_key = str(entry.get("instrument_token") or raw_key).strip()
                    if norm_key:
                        quotes[norm_key] = entry

        if client is not None:
            await _fetch_with(client)
        else:
            async with httpx.AsyncClient(timeout=20.0) as local_client:
                await _fetch_with(local_client)

        return quotes

    async def screen_stocks_in_play(
        self,
        watchlist_rows: list[dict[str, Any]],
        max_candidates: int | None = None,
    ) -> list[dict[str, Any]]:
        """Stage 1 screener ranking Nifty 200 eligible stocks by gap, range, and turnover."""
        default_cap = int(getattr(self.settings, "screener_max_active_keys", 80) or 80)
        cap = int(max_candidates if max_candidates is not None else default_cap)
        if cap <= 0:
            return []

        eligible: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for row in watchlist_rows:
            if not bool(row.get("is_active", False)):
                continue
            if bool(row.get("is_frozen", False)) or bool(row.get("is_asm_gsm", False)):
                continue
            if not bool(row.get("is_nifty_200", False)):
                continue
            upstox_key = str(row.get("upstox_key") or "").strip()
            if not upstox_key or upstox_key in seen_keys:
                continue
            seen_keys.add(upstox_key)
            eligible.append(row)

        if not eligible:
            return []

        quotes = await self.fetch_batch_quotes(
            [str(row["upstox_key"]).strip() for row in eligible]
        )
        if not quotes:
            return [
                {
                    "symbol": str(row.get("symbol") or row.get("upstox_key") or "").strip(),
                    "upstox_key": str(row.get("upstox_key") or "").strip(),
                    "ltp": 0.0,
                    "gap_pct": 0.0,
                    "intraday_range_pct": 0.0,
                    "volume": 0,
                    "score": 0.0,
                    "fallback": True,
                }
                for row in eligible[:cap]
            ]

        min_price = float(getattr(self.settings, "min_stock_price", 100.0) or 100.0)
        max_price = float(getattr(self.settings, "max_stock_price", 1850.0) or 1850.0)

        scored: list[dict[str, Any]] = []
        for row in eligible:
            upstox_key = str(row["upstox_key"]).strip()
            entry = quotes.get(upstox_key)
            if not entry:
                continue

            ltp = _to_float(entry.get("last_price") or entry.get("ltp"))
            if ltp <= 0 or not (min_price <= ltp <= max_price):
                continue

            ohlc = entry.get("ohlc")
            ohlc_dict = ohlc if isinstance(ohlc, dict) else {}
            open_price = _to_float(ohlc_dict.get("open") or entry.get("open"))
            high_price = _to_float(ohlc_dict.get("high") or entry.get("high"))
            low_price = _to_float(ohlc_dict.get("low") or entry.get("low"))
            net_change = _to_float(entry.get("net_change"))

            prev_close = _to_float(entry.get("prev_close"))
            if prev_close <= 0 and "net_change" in entry and (ltp - net_change) > 0:
                prev_close = ltp - net_change
            if prev_close <= 0:
                prev_close = _to_float(ohlc_dict.get("close"))

            if open_price > 0 and prev_close > 0:
                gap_pct = (open_price - prev_close) / prev_close * 100.0
            elif prev_close > 0:
                gap_pct = net_change / prev_close * 100.0
            else:
                gap_pct = 0.0

            if high_price >= low_price and (high_price > 0 or low_price > 0):
                intraday_range_pct = (high_price - low_price) / ltp * 100.0
            else:
                intraday_range_pct = 0.0

            volume = max(0, int(_to_float(entry.get("volume"))))
            turnover = ltp * volume
            score = (
                abs(gap_pct) * 2.0
                + intraday_range_pct * 1.5
                + math.log10(max(turnover, 1.0))
            )

            scored.append(
                {
                    "symbol": str(row.get("symbol") or upstox_key).strip(),
                    "upstox_key": upstox_key,
                    "ltp": round(ltp, 2),
                    "gap_pct": round(gap_pct, 4),
                    "intraday_range_pct": round(intraday_range_pct, 4),
                    "volume": volume,
                    "score": round(score, 4),
                    "fallback": False,
                }
            )

        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[:cap]

    def get_nifty_regime(self) -> tuple[bool, bool]:
        """Return ``(nifty_above_20_ema, nifty_above_50_ema)``; fail-safe ``(False, False)``."""
        nifty_candles = self._daily_candles.get(NIFTY_50_KEY)
        stats = self._daily_stats.get(NIFTY_50_KEY)

        if nifty_candles:
            closes = [float(c.close) for c in nifty_candles]
            ema_20 = _compute_ema(closes, 20)
            ema_50 = _compute_ema(closes, 50)
            fallback_close = closes[-1]
        elif stats is not None:
            ema_20 = float(stats.ema_20)
            ema_50 = (
                float(self._nifty_ema_50)
                if self._nifty_ema_50 is not None
                else float(stats.sma_50)
            )
            fallback_close = float(stats.prev_close)
        else:
            return False, False

        live_price = self._latest_ltp.get(NIFTY_50_KEY)
        if live_price is not None and live_price > 0:
            nifty_price = float(live_price)
        elif stats is not None and stats.ltp > 0:
            nifty_price = float(stats.ltp)
        else:
            nifty_price = fallback_close

        if nifty_price <= 0:
            return False, False

        above_20 = bool(ema_20 > 0 and nifty_price > ema_20)
        above_50 = bool(ema_50 > 0 and nifty_price > ema_50)
        return above_20, above_50

    def get_opening_range(self, upstox_key: str) -> tuple[float, float] | None:
        """Return ``(ORH, ORL)`` accumulated during 09:15-09:30 IST, if available."""
        return self._opening_range.get(upstox_key)

    def get_intraday_rvol(
        self, upstox_key: str, candle_ts: datetime | None = None
    ) -> float:
        """Return time-normalized intraday RVOL vs 20-day ADV, or 1m 20-bar fallback."""
        ts_ist = (
            _to_ist(candle_ts)
            if candle_ts is not None
            else (self._latest_ltp_ts.get(upstox_key) or now_ist())
        )
        session_start = ts_ist.replace(hour=9, minute=15, second=0, microsecond=0)
        elapsed_minutes = max(0.0, (ts_ist - session_start).total_seconds() / 60.0)
        time_fraction = max(0.05, min(1.0, elapsed_minutes / 375.0))

        stats = self._daily_stats.get(upstox_key)
        session_vol = self._session_volume.get(upstox_key, 0)
        if stats is not None and stats.avg_daily_volume_20 > 0 and session_vol > 0:
            expected_vol = stats.avg_daily_volume_20 * time_fraction
            if expected_vol > 0:
                return round(session_vol / expected_vol, 4)

        buf = self._candles_1m.get(upstox_key)
        if not buf:
            return 0.0
        recent = list(buf)[-20:]
        latest_vol = float(recent[-1].volume)
        ma_20 = sum(float(c.volume) for c in recent) / len(recent)
        if ma_20 <= 0:
            return 0.0
        return round(latest_vol / ma_20, 4)

    def get_gap_pct(self, upstox_key: str) -> float:
        """Return opening gap percentage ``(session_open - prev_close) / prev_close * 100``."""
        stats = self._daily_stats.get(upstox_key)
        session_open = self._session_open_price.get(upstox_key)
        if (
            stats is None
            or stats.prev_close <= 0
            or session_open is None
            or session_open <= 0
        ):
            return 0.0
        return round(((session_open - stats.prev_close) / stats.prev_close) * 100.0, 4)
