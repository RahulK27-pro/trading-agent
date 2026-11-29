"""Deterministic Gate 1 + Gate 2 quant scanner with cooldown and strategy setup filters."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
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
from app.engine.classifier import (
    MarketSnapshot,
    RiskConfig,
    TradeClassifier,
    TradeType,
)
from app.models import (
    Candle,
    DailyStockStats,
    ScannerTrigger,
    TradeSide,
    WatchlistItem,
)

logger = logging.getLogger(__name__)

MIN_BARS_REQUIRED = 21


@dataclass(frozen=True)
class _SetupMatch:
    """Matched Gate 2 strategy setup with directional bias and audit reasons."""

    side_bias: TradeSide
    strategy_name: str
    reasons: list[str]
    is_episodic_pivot: bool = False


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


def _compute_days_to_earnings(
    next_earnings_date: date | None, current_date: date
) -> int | None:
    """Return non-negative calendar days until next earnings, or None if unknown/past."""
    if next_earnings_date is None:
        return None
    delta = (next_earnings_date - current_date).days
    return delta if delta >= 0 else None


def _match_swing_setup(
    *,
    daily_stats: DailyStockStats,
    close_price: float,
    open_price: float,
    low_price: float,
    latest_volume: int,
    volume_ma_20: float,
    volume_ratio: float,
    vwap: float,
    ema_9: float,
    ema_21: float,
    gap_pct: float,
    rvol: float,
    orh: float | None,
    prior_5_bar_high: float,
) -> _SetupMatch | None:
    """Evaluate Gate 2 CNC Swing strategy setups."""
    breaking_higher = (
        orh is not None and close_price > orh
    ) or close_price > prior_5_bar_high

    # 1. Episodic Pivot (EP)
    if (
        gap_pct >= 5.0
        and rvol >= 2.0
        and close_price > open_price
        and close_price > vwap
        and breaking_higher
    ):
        return _SetupMatch(
            side_bias="BUY",
            strategy_name="Episodic Pivot",
            is_episodic_pivot=True,
            reasons=[
                f"Episodic Pivot gap +{gap_pct:.2f}% with RVOL {rvol:.2f}x",
                f"Bullish close above VWAP ({close_price:.2f} > {vwap:.2f})",
                (
                    f"Breakout above ORH ({orh:.2f})"
                    if orh is not None and close_price > orh
                    else f"Breakout above prior 5-bar high ({prior_5_bar_high:.2f})"
                ),
            ],
        )

    # 2. Minervini SEPA Pullback
    trend_template = (
        daily_stats.sma_50 > daily_stats.sma_150 > daily_stats.sma_200 > 0
        and close_price > daily_stats.sma_50
        and daily_stats.high_52w > 0
        and close_price >= 0.75 * daily_stats.high_52w
    )
    near_ema_20 = daily_stats.ema_20 > 0 and (
        abs(close_price - daily_stats.ema_20) / daily_stats.ema_20 <= 0.03
        or (
            low_price <= daily_stats.ema_20 * 1.015
            and close_price >= daily_stats.ema_20 * 0.98
        )
    )
    if (
        trend_template
        and near_ema_20
        and close_price > open_price
        and latest_volume >= 1.5 * volume_ma_20
    ):
        return _SetupMatch(
            side_bias="BUY",
            strategy_name="Minervini SEPA Pullback",
            reasons=[
                "SEPA Stage-2 alignment (Close > 50 > 150 > 200 SMA, within 25% of 52W high)",
                f"Pullback bounce near 20 EMA ({daily_stats.ema_20:.2f})",
                f"Green reversal candle on {volume_ratio:.2f}x volume",
            ],
        )

    # 3. Connors Mean-Reversion (RSI-2)
    above_200 = (
        close_price > daily_stats.sma_200
        if daily_stats.sma_200 > 0
        else bool(daily_stats.above_200_dma)
    )
    if above_200 and daily_stats.rsi_2 < 10.0 and close_price > open_price:
        return _SetupMatch(
            side_bias="BUY",
            strategy_name="Connors RSI-2",
            reasons=[
                "Stock above 200 DMA",
                f"Connors RSI(2)={daily_stats.rsi_2:.2f} < 10 oversold pullback",
                f"Green 1m reversal close ({close_price:.2f} > {open_price:.2f})",
            ],
        )

    # 4. Qullamaggie Momentum Breakout
    if (
        ema_9 > ema_21
        and close_price > vwap
        and close_price > open_price
        and latest_volume >= 1.5 * volume_ma_20
        and breaking_higher
    ):
        return _SetupMatch(
            side_bias="BUY",
            strategy_name="Qullamaggie Momentum Breakout",
            reasons=[
                f"EMA9 > EMA21 bullish alignment ({ema_9:.2f} > {ema_21:.2f})",
                f"Close above VWAP ({close_price:.2f} > {vwap:.2f})",
                f"Volume surge {volume_ratio:.2f}x 20-bar MA",
                (
                    f"Breakout above ORH ({orh:.2f})"
                    if orh is not None and close_price > orh
                    else f"Breakout above prior 5-bar high ({prior_5_bar_high:.2f})"
                ),
            ],
        )

    return None


def _match_intraday_setup(
    *,
    now_t: time,
    candles: list[Candle],
    session_date: date,
    close_price: float,
    open_price: float,
    high_price: float,
    low_price: float,
    latest_volume: int,
    prior_volume: int,
    volume_ma_20: float,
    volume_ratio: float,
    vwap: float,
    ema_9: float,
    ema_21: float,
    rsi_14: float,
    gap_pct: float,
    orh: float | None,
    orl: float | None,
) -> _SetupMatch | None:
    """Evaluate Gate 2 MIS Intraday setups within strict RULEBOOK time windows."""
    # 1. Gap-and-Go [09:25 - 10:15]
    if time(9, 25) <= now_t <= time(10, 15) and 2.0 <= abs(gap_pct) <= 5.0:
        session_prior = [
            c for c in candles[:-1] if _to_ist(c.timestamp).date() == session_date
        ]
        ref_bars = session_prior if session_prior else candles[-6:-1]
        recent_high = max(float(bar.high) for bar in ref_bars)
        recent_low = min(float(bar.low) for bar in ref_bars)

        if (
            gap_pct >= 2.0
            and close_price > vwap
            and close_price > open_price
            and close_price > recent_high
        ):
            return _SetupMatch(
                side_bias="BUY",
                strategy_name="Gap-and-Go",
                reasons=[
                    f"Gap-and-Go +{gap_pct:.2f}% holding above VWAP ({vwap:.2f})",
                    f"Breaking intraday high ({recent_high:.2f})",
                    f"Volume ratio {volume_ratio:.2f}x",
                ],
            )
        if (
            gap_pct <= -2.0
            and close_price < vwap
            and close_price < open_price
            and close_price < recent_low
        ):
            return _SetupMatch(
                side_bias="SELL",
                strategy_name="Gap-and-Go",
                reasons=[
                    f"Gap-and-Go {gap_pct:.2f}% holding below VWAP ({vwap:.2f})",
                    f"Breaking intraday low ({recent_low:.2f})",
                    f"Volume ratio {volume_ratio:.2f}x",
                ],
            )

    # 09:25 - 09:30 is exclusively reserved for qualifying Gap-and-Go setups.
    if time(9, 25) <= now_t < time(9, 30):
        return None

    # 2. Opening Range Breakout (ORB) [09:30 - 10:30]
    if (
        time(9, 30) <= now_t <= time(10, 30)
        and orh is not None
        and orl is not None
        and latest_volume >= 1.5 * volume_ma_20
    ):
        if close_price > orh and close_price > vwap and close_price > open_price:
            return _SetupMatch(
                side_bias="BUY",
                strategy_name="ORB",
                reasons=[
                    f"ORB upside breakout ({close_price:.2f} > ORH {orh:.2f})",
                    f"Aligned above VWAP ({vwap:.2f})",
                    f"Volume surge {volume_ratio:.2f}x 20-bar MA",
                ],
            )
        if close_price < orl and close_price < vwap and close_price < open_price:
            return _SetupMatch(
                side_bias="SELL",
                strategy_name="ORB",
                reasons=[
                    f"ORB downside breakdown ({close_price:.2f} < ORL {orl:.2f})",
                    f"Aligned below VWAP ({vwap:.2f})",
                    f"Volume surge {volume_ratio:.2f}x 20-bar MA",
                ],
            )

    # 3. Institutional VWAP Pullback [10:30 - 12:00 or 14:00 - 14:30]
    in_vwap_window = (time(10, 30) <= now_t <= time(12, 0)) or (
        time(14, 0) <= now_t <= time(14, 30)
    )
    if in_vwap_window:
        recent_window = candles[-5:]
        if (
            ema_9 > ema_21
            and close_price > vwap
            and close_price > open_price
            and any(float(bar.low) <= vwap * 1.003 for bar in recent_window)
        ):
            return _SetupMatch(
                side_bias="BUY",
                strategy_name="Institutional VWAP Pullback",
                reasons=[
                    f"Uptrend EMA9 > EMA21 ({ema_9:.2f} > {ema_21:.2f})",
                    f"Clean bullish rejection off VWAP ({vwap:.2f})",
                    f"Volume ratio {volume_ratio:.2f}x",
                ],
            )
        if (
            ema_9 < ema_21
            and close_price < vwap
            and close_price < open_price
            and any(float(bar.high) >= vwap * 0.997 for bar in recent_window)
        ):
            return _SetupMatch(
                side_bias="SELL",
                strategy_name="Institutional VWAP Pullback",
                reasons=[
                    f"Downtrend EMA9 < EMA21 ({ema_9:.2f} < {ema_21:.2f})",
                    f"Clean bearish rejection off VWAP ({vwap:.2f})",
                    f"Volume ratio {volume_ratio:.2f}x",
                ],
            )

    # 4. Exhaustion Reversal to VWAP [10:30 - 14:00]
    #    - Snapback distance must be >= 1.2% (bans < 1% scalps).
    #    - Never short a rising parabolic breakout: SELL requires red close + upper rejection wick + declining volume.
    if (
        time(10, 30) <= now_t <= time(14, 0)
        and vwap > 0
        and abs(close_price - vwap) / vwap >= 0.012
        and latest_volume < prior_volume
    ):
        bar_range = high_price - low_price
        if bar_range > 0:
            upper_wick = high_price - max(open_price, close_price)
            lower_wick = min(open_price, close_price) - low_price
            vwap_dist_pct = abs(close_price - vwap) / vwap * 100.0

            if (
                close_price > vwap
                and rsi_14 > 80.0
                and close_price < open_price
                and upper_wick >= 0.35 * bar_range
            ):
                return _SetupMatch(
                    side_bias="SELL",
                    strategy_name="Exhaustion Reversal to VWAP",
                    reasons=[
                        f"Extended +{vwap_dist_pct:.2f}% above VWAP ({vwap:.2f})",
                        f"Overbought RSI(14)={rsi_14:.1f} > 80 with upper rejection wick",
                        f"Declining volume ({latest_volume} < {prior_volume}) and red reversal close",
                    ],
                )
            if (
                close_price < vwap
                and rsi_14 < 20.0
                and close_price > open_price
                and lower_wick >= 0.35 * bar_range
            ):
                return _SetupMatch(
                    side_bias="BUY",
                    strategy_name="Exhaustion Reversal to VWAP",
                    reasons=[
                        f"Extended -{vwap_dist_pct:.2f}% below VWAP ({vwap:.2f})",
                        f"Oversold RSI(14)={rsi_14:.1f} < 20 with bullish lower rejection wick",
                        f"Declining volume ({latest_volume} < {prior_volume}) and green reversal close",
                    ],
                )

    return None


class QuantScanner:
    """Evaluates closed 1-minute candles through Gate 1 Classifier and Gate 2 Setups."""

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
        if (
            not upstox_key
            or upstox_key == NIFTY_50_KEY
            or upstox_key.startswith("NSE_INDEX|")
        ):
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

    def _collect_candles(
        self, upstox_key: str, candle: Candle, candle_ts: datetime
    ) -> list[Candle]:
        candles = list(
            self.upstox_feed.get_candles(upstox_key, interval="1m", limit=120)
        )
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
        """Evaluate Gate 1 classifier and Gate 2 indicators on a closed 1m candle."""
        item = await self._resolve_watchlist_item(upstox_key)
        if item is None:
            return None

        if item.is_frozen or item.is_asm_gsm or not item.is_nifty_200:
            logger.debug(
                "Skipping banned/frozen stock %s (frozen=%s, asm_gsm=%s, nifty200=%s)",
                item.symbol,
                item.is_frozen,
                item.is_asm_gsm,
                item.is_nifty_200,
            )
            return None

        candle_ts = _to_ist(candle.timestamp)
        if self._is_in_cooldown(upstox_key, candle_ts):
            return None

        daily_stats = self.upstox_feed.get_daily_stats(upstox_key)
        if daily_stats is None:
            logger.debug("Missing daily stats for %s", upstox_key)
            return None

        candles = self._collect_candles(upstox_key, candle, candle_ts)
        if len(candles) < MIN_BARS_REQUIRED:
            return None

        latest = candles[-1]
        close_price = float(latest.close)
        open_price = float(latest.open)
        high_price = float(latest.high)
        low_price = float(latest.low)
        latest_volume = max(0, int(latest.volume))
        prior_volume = max(0, int(candles[-2].volume))

        gap_pct = float(self.upstox_feed.get_gap_pct(upstox_key))
        rvol = float(self.upstox_feed.get_intraday_rvol(upstox_key, candle_ts))
        nifty_20, nifty_50 = self.upstox_feed.get_nifty_regime()
        days_to_earnings = _compute_days_to_earnings(
            item.next_earnings_date, candle_ts.date()
        )
        is_gap_and_go_candidate = (
            2.0 <= abs(gap_pct) <= 5.0
            and time(9, 25) <= candle_ts.time() <= time(10, 15)
        )

        above_50_dma = (
            close_price > daily_stats.sma_50
            if daily_stats.sma_50 > 0
            else bool(daily_stats.above_50_dma)
        )
        above_200_dma = (
            close_price > daily_stats.sma_200
            if daily_stats.sma_200 > 0
            else bool(daily_stats.above_200_dma)
        )

        snap = MarketSnapshot(
            symbol=item.symbol,
            ltp=close_price,
            adr_pct=float(daily_stats.adr_pct),
            avg_daily_volume=int(daily_stats.avg_daily_volume_20),
            rvol=rvol,
            above_50_dma=above_50_dma,
            above_200_dma=above_200_dma,
            nifty_above_20_ema=bool(nifty_20),
            nifty_above_50_ema=bool(nifty_50),
            days_to_earnings=days_to_earnings,
            is_gap_and_go_candidate=is_gap_and_go_candidate,
            gap_pct=gap_pct,
        )

        # Gate 1: Swing vs Intraday vs Ignore Classifier
        classification = TradeClassifier(
            RiskConfig.from_settings(self.settings)
        ).classify(snap, current_time=candle_ts.time())
        if classification.trade_type == TradeType.IGNORE:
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

        volume_ratio = latest_volume / volume_ma_20
        opening_range = self.upstox_feed.get_opening_range(upstox_key)
        orh, orl = opening_range if opening_range is not None else (None, None)
        prior_5_bar_high = max(float(bar.high) for bar in candles[-6:-1])

        # Gate 2: Strategy Setup Filter
        if classification.trade_type == TradeType.SWING:
            match = _match_swing_setup(
                daily_stats=daily_stats,
                close_price=close_price,
                open_price=open_price,
                low_price=low_price,
                latest_volume=latest_volume,
                volume_ma_20=volume_ma_20,
                volume_ratio=volume_ratio,
                vwap=vwap,
                ema_9=ema_9,
                ema_21=ema_21,
                gap_pct=gap_pct,
                rvol=rvol,
                orh=orh,
                prior_5_bar_high=prior_5_bar_high,
            )
        else:
            match = _match_intraday_setup(
                now_t=candle_ts.time(),
                candles=candles,
                session_date=candle_ts.date(),
                close_price=close_price,
                open_price=open_price,
                high_price=high_price,
                low_price=low_price,
                latest_volume=latest_volume,
                prior_volume=prior_volume,
                volume_ma_20=volume_ma_20,
                volume_ratio=volume_ratio,
                vwap=vwap,
                ema_9=ema_9,
                ema_21=ema_21,
                rsi_14=rsi_14,
                gap_pct=gap_pct,
                orh=orh,
                orl=orl,
            )

        if match is None:
            return None

        self._last_triggered_at[upstox_key] = candle_ts
        reasons = [classification.reason, *match.reasons]

        return ScannerTrigger(
            symbol=item.symbol,
            isin=item.isin,
            upstox_key=upstox_key,
            groww_symbol=item.groww_symbol,
            side_bias=match.side_bias,
            trade_type=classification.trade_type.value,  # type: ignore[arg-type]
            strategy_name=match.strategy_name,
            trigger_price=round(close_price, 2),
            vwap=round(vwap, 2),
            ema_9=round(ema_9, 2),
            ema_21=round(ema_21, 2),
            rsi_14=round(rsi_14, 2),
            volume=latest_volume,
            volume_ma_20=round(volume_ma_20, 2),
            volume_ratio=round(volume_ratio, 2),
            rvol=round(rvol, 2),
            gap_pct=round(gap_pct, 2),
            adr_pct=round(float(daily_stats.adr_pct), 2),
            adr_points=round(float(daily_stats.adr_points), 2),
            atr_14=round(float(daily_stats.atr_14), 2),
            orh=round(orh, 2) if orh is not None else None,
            orl=round(orl, 2) if orl is not None else None,
            is_episodic_pivot=match.is_episodic_pivot,
            triggered_at=candle_ts,
            reasons=reasons,
        )
