"""Upstox WebSocket v3 live feed, 1m/5m candle builder, and v3/v2 REST market data client."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote

import httpx

try:
    import upstox_client
except ImportError:  # pragma: no cover - optional in environments without SDK
    upstox_client = None  # type: ignore[assignment]

from app.db import IST, now_ist
from app.models import Candle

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

        unit, num = _INTERVAL_MAP[interval]
        encoded_key = quote(upstox_key, safe="")
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

        candles_by_ts: dict[datetime, Candle] = {}

        async with httpx.AsyncClient(timeout=20.0) as client:
            if interval != "day":
                intraday_url = (
                    f"{UPSTOX_API_BASE}/v3/historical-candle/intraday/"
                    f"{encoded_key}/{unit}/{num}"
                )
                try:
                    resp = await client.get(intraday_url, headers=headers)
                    resp.raise_for_status()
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
                lookback_days = max(60, count * 2) if interval == "day" else max(7, count // 15)
                from_date = to_date - timedelta(days=lookback_days)
                hist_url = (
                    f"{UPSTOX_API_BASE}/v3/historical-candle/"
                    f"{encoded_key}/{unit}/{num}/{to_date.isoformat()}/{from_date.isoformat()}"
                )
                try:
                    resp = await client.get(hist_url, headers=headers)
                    resp.raise_for_status()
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
