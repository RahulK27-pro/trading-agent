"""Deterministic Gate 1 + Gate 2 quant scanner with regime, hygiene, and modular strategies."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Callable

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
from app.config import get_tier_feature_flags
from app.db import IST, get_supabase, now_ist
from app.engine.anti_loss import RiskConfig, TradeType
from app.engine.classifier import MarketSnapshot, TradeClassifier
from app.engine.hygiene import (
    HygieneInput,
    check_exchange_hygiene,
    check_fundamental_screen,
)
from app.engine.regime import compute_smoothed_breadth, evaluate_market_regime
from app.engine.strategies import (
    StrategyContext,
    StrategySignal,
    evaluate_intraday_cpr_pdh,
    evaluate_intraday_orb_vwap,
    evaluate_swing_darvas,
    evaluate_swing_ep_pead,
    evaluate_swing_pullback,
    evaluate_swing_vcp_sepa,
)
from app.models import (
    Candle,
    DailyStockStats,
    ScannerTrigger,
    WatchlistItem,
)

logger = logging.getLogger(__name__)

MIN_BARS_REQUIRED = 21
_FULL_DAY_1M_CANDLES_LIMIT = 400
_WATCHLIST_CACHE_TTL = timedelta(minutes=5)

_StrategyEvaluator = Callable[[StrategyContext], StrategySignal | None]
_SWING_EVALUATORS: tuple[_StrategyEvaluator, ...] = (
    evaluate_swing_ep_pead,
    evaluate_swing_vcp_sepa,
    evaluate_swing_pullback,
    evaluate_swing_darvas,
)
_INTRADAY_EVALUATORS: tuple[_StrategyEvaluator, ...] = (
    evaluate_intraday_cpr_pdh,
    evaluate_intraday_orb_vwap,
)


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


def _compute_session_vwap_metrics(
    df: pd.DataFrame, session_date: date
) -> tuple[float, float, float | None, float | None]:
    """Compute cumulative session VWAP, normalized slope, and +/-2SD bands."""
    session_df = df[df["session_date"] == session_date]
    if session_df.empty:
        session_df = df

    tp = (session_df["high"] + session_df["low"] + session_df["close"]) / 3.0
    vol = session_df["volume"].clip(lower=0.0)
    cum_vol = vol.cumsum()
    total_vol = float(vol.sum())

    if total_vol <= 0.0:
        vwap = float(tp.mean())
        vwap_series = tp.expanding().mean()
    else:
        cum_tp_vol = (tp * vol).cumsum()
        vwap_series = (cum_tp_vol / cum_vol.replace(0.0, float("nan"))).ffill().fillna(tp)
        vwap = float(vwap_series.iloc[-1])

    slope = 0.0
    if len(vwap_series) >= 5:
        base = float(vwap_series.iloc[-5])
        if base > 0.0:
            slope = (vwap - base) / base

    upper_2sd: float | None = None
    lower_2sd: float | None = None
    if len(session_df) >= 2 and vwap > 0.0:
        if total_vol > 0.0:
            variance = float(((tp - vwap) ** 2 * vol).sum() / total_vol)
        else:
            variance = float(((tp - vwap) ** 2).mean())
        std = variance**0.5
        if std > 0.0:
            upper_2sd = round(vwap + 2.0 * std, 2)
            lower_2sd = round(max(0.01, vwap - 2.0 * std), 2)

    return vwap, slope, upper_2sd, lower_2sd


def _compute_adx(candles: list[Candle], period: int = 14) -> float | None:
    """Compute Wilder ADX(period) on OHLC bars, or None if insufficient bars."""
    if len(candles) < (period * 2):
        return None

    high = pd.Series([float(c.high) for c in candles], dtype="float64")
    low = pd.Series([float(c.low) for c in candles], dtype="float64")
    close = pd.Series([float(c.close) for c in candles], dtype="float64")

    if ta is not None:
        adx_df = ta.adx(high, low, close, length=period)
        col = f"ADX_{period}"
        if adx_df is not None and col in adx_df.columns:
            val = adx_df[col].iloc[-1]
            if pd.notna(val):
                return float(val)

    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = up_move.where((up_move > down_move) & (up_move > 0.0), 0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0.0), 0.0)

    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)

    alpha = 1.0 / period
    atr = tr.ewm(alpha=alpha, min_periods=period, adjust=False).mean()
    plus_di = 100.0 * plus_dm.ewm(alpha=alpha, min_periods=period, adjust=False).mean() / atr
    minus_di = 100.0 * minus_dm.ewm(alpha=alpha, min_periods=period, adjust=False).mean() / atr
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, float("nan"))
    adx_val = dx.ewm(alpha=alpha, min_periods=period, adjust=False).mean().iloc[-1]
    return float(adx_val) if pd.notna(adx_val) else None


def _resample_candles(candles_1m: list[Candle], minutes: int) -> list[Candle]:
    """Resample 1m candles into fixed N-minute OHLCV candles in IST."""
    if not candles_1m:
        return []

    buckets: dict[datetime, list[Candle]] = {}
    for bar in candles_1m:
        ts = _to_ist(bar.timestamp)
        bucket_min = (ts.minute // minutes) * minutes
        bucket_ts = ts.replace(minute=bucket_min, second=0, microsecond=0)
        buckets.setdefault(bucket_ts, []).append(bar)

    resampled: list[Candle] = []
    for bucket_ts in sorted(buckets):
        group = buckets[bucket_ts]
        resampled.append(
            Candle(
                timestamp=bucket_ts,
                open=float(group[0].open),
                high=max(float(b.high) for b in group),
                low=min(float(b.low) for b in group),
                close=float(group[-1].close),
                volume=sum(max(0, int(b.volume)) for b in group),
            )
        )
    return resampled


def _compute_days_to_earnings(
    next_earnings_date: date | None, current_date: date
) -> int | None:
    """Return non-negative calendar days until next earnings, or None if unknown/past."""
    if next_earnings_date is None:
        return None
    delta = (next_earnings_date - current_date).days
    return delta if delta >= 0 else None


def _compute_5m_indicators(
    candles_5m: list[Candle],
) -> tuple[float, float, float, float]:
    """Compute (ema_9_5m, ema_21_5m, rsi_14_5m, volume_ratio_5m) when >= 21 5m bars exist."""
    if len(candles_5m) < MIN_BARS_REQUIRED:
        return 0.0, 0.0, 50.0, 1.0

    closes_5m = pd.Series([float(c.close) for c in candles_5m], dtype="float64")
    vols_5m = pd.Series(
        [float(max(0, int(c.volume))) for c in candles_5m], dtype="float64"
    )
    ema_9_5m = _compute_ema(closes_5m, length=9)
    ema_21_5m = _compute_ema(closes_5m, length=21)
    rsi_14_5m = _compute_rsi(closes_5m, length=14)
    vol_ma_5m = _compute_volume_ma(vols_5m, length=20)
    latest_vol_5m = float(max(0, int(candles_5m[-1].volume)))
    volume_ratio_5m = (latest_vol_5m / vol_ma_5m) if vol_ma_5m > 0.0 else 1.0
    return ema_9_5m, ema_21_5m, rsi_14_5m, volume_ratio_5m


def _dispatch_strategy(
    trade_type: TradeType,
    ctx: StrategyContext,
) -> StrategySignal | None:
    """Dispatch `StrategyContext` to modular evaluators for the classified trade type."""
    evaluators = (
        _SWING_EVALUATORS if trade_type == TradeType.SWING else _INTRADAY_EVALUATORS
    )
    for evaluator in evaluators:
        signal = evaluator(ctx)
        if signal is not None:
            return signal
    return None


class QuantScanner:
    """Evaluates closed 1-minute candles through Regime, Hygiene, Gate 1, and Gate 2."""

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
        self._cooldown_until: dict[str, datetime] = {}
        self._consumed_virgin_cprs: dict[tuple[date, str], set[tuple[float, float]]] = {}
        self._cache_lock = asyncio.Lock()
        self._cache_refresh_attempted: bool = False
        self._cache_refreshed_at: datetime | None = None
        self._manual_seeded: bool = False
        self._account_equity: float | None = None

    def _get_supabase(self) -> Client:
        return self._supabase if self._supabase is not None else get_supabase()

    def _is_cache_stale(self) -> bool:
        return (
            not self._cache_refresh_attempted
            or self._cache_refreshed_at is None
            or (datetime.now() - self._cache_refreshed_at) >= _WATCHLIST_CACHE_TTL
        )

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

    async def _refresh_watchlist_cache_locked(self) -> None:
        """Fetch active watchlist rows from Supabase while holding `_cache_lock`."""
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
        try:
            sys_res = await asyncio.to_thread(
                lambda: sb.table("system_state")
                .select("account_equity")
                .eq("id", "default")
                .execute()
            )
            rows = sys_res.data if isinstance(sys_res.data, list) else []
            if rows and isinstance(rows[0], dict):
                raw_eq = rows[0].get("account_equity")
                if raw_eq is not None:
                    eq_val = float(raw_eq)
                    if eq_val > 0:
                        self._account_equity = eq_val
        except Exception as exc:
            logger.debug("Optional system_state equity refresh skipped: %s", exc)
        logger.info(
            "QuantScanner watchlist cache refreshed (%d active keys).",
            len(self._watchlist_by_key),
        )

    async def refresh_watchlist_cache(self) -> None:
        """Load active watchlist rows from Supabase keyed by ``upstox_key``."""
        async with self._cache_lock:
            await self._refresh_watchlist_cache_locked()

    async def _resolve_watchlist_item(self, upstox_key: str) -> WatchlistItem | None:
        """Resolve an active watchlist item or controlled NSE_EQ fallback if unseeded."""
        if (
            not upstox_key
            or upstox_key == NIFTY_50_KEY
            or upstox_key.startswith("NSE_INDEX|")
        ):
            return None

        if not self._manual_seeded and self._is_cache_stale():
            async with self._cache_lock:
                if not self._manual_seeded and self._is_cache_stale():
                    await self._refresh_watchlist_cache_locked()

        item = self._watchlist_by_key.get(upstox_key)
        if item is not None:
            return item if item.is_active else None

        if self._watchlist_by_key:
            return None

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

    def extend_cooldown(
        self,
        upstox_key: str,
        minutes: int = 45,
        reference_ts: datetime | None = None,
    ) -> None:
        """Extend per-instrument scanner cooldown after a downstream rejection."""
        if not upstox_key or minutes <= 0:
            return
        anchor_ts = reference_ts or self._last_triggered_at.get(upstox_key) or now_ist()
        until = _to_ist(anchor_ts) + timedelta(minutes=minutes)
        existing = self._cooldown_until.get(upstox_key)
        if existing is None or until > existing:
            self._cooldown_until[upstox_key] = until

    def _is_in_cooldown(self, upstox_key: str, candle_ts: datetime) -> bool:
        cooldown_until = self._cooldown_until.get(upstox_key)
        if cooldown_until is not None and candle_ts < _to_ist(cooldown_until):
            return True
        last_ts = self._last_triggered_at.get(upstox_key)
        if last_ts is None:
            return False
        cooldown_minutes = int(getattr(self.settings, "cooldown_minutes", 15) or 15)
        elapsed = candle_ts - _to_ist(last_ts)
        return elapsed < timedelta(minutes=cooldown_minutes)

    def _record_consumed_virgin_cpr(
        self,
        cpr_key: tuple[date, str],
        ctx: StrategyContext,
        signal: StrategySignal,
    ) -> None:
        """Mark a triggered Virgin CPR band as consumed for the rest of the session."""
        if signal.strategy_name != "Virgin CPR Reversal":
            return
        session_date = cpr_key[0]
        stale_keys = [k for k in self._consumed_virgin_cprs if k[0] < session_date]
        for k in stale_keys:
            self._consumed_virgin_cprs.pop(k, None)

        consumed = self._consumed_virgin_cprs.setdefault(cpr_key, set())
        reason_text = " ".join(signal.reasons)
        for raw_bc, raw_tc in ctx.virgin_cprs:
            bc, tc = min(raw_bc, raw_tc), max(raw_bc, raw_tc)
            if f"[{bc:.2f}, {tc:.2f}]" in reason_text:
                consumed.add((raw_bc, raw_tc))
                consumed.add((bc, tc))

    def _collect_candles(
        self, upstox_key: str, candle: Candle, candle_ts: datetime
    ) -> list[Candle]:
        candles = list(
            self.upstox_feed.get_candles(
                upstox_key, interval="1m", limit=_FULL_DAY_1M_CANDLES_LIMIT
            )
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

    def _resolve_timeframe_candles(
        self,
        upstox_key: str,
        interval: str,
        minutes: int,
        candles_1m: list[Candle],
        limit: int,
    ) -> list[Candle]:
        """Return cached higher-timeframe candles or resample from 1m bars."""
        cached = list(
            self.upstox_feed.get_candles(upstox_key, interval=interval, limit=limit)
        )
        if cached:
            return cached
        return _resample_candles(candles_1m, minutes)

    async def on_candle_closed(
        self, upstox_key: str, candle: Candle
    ) -> ScannerTrigger | None:
        """Evaluate Regime, Hygiene, Gate 1 Classifier, and Gate 2 Modular Strategies."""
        item = await self._resolve_watchlist_item(upstox_key)
        if item is None:
            return None

        candle_ts = _to_ist(candle.timestamp)
        if self._is_in_cooldown(upstox_key, candle_ts):
            return None

        daily_stats: DailyStockStats | None = self.upstox_feed.get_daily_stats(upstox_key)
        if daily_stats is None:
            logger.debug("Missing daily stats for %s", upstox_key)
            return None

        candles = self._collect_candles(upstox_key, candle, candle_ts)
        if len(candles) < MIN_BARS_REQUIRED:
            return None

        # 1. Evaluate 4-Tier Market Regime once per candle
        nifty_close, nifty_ema_20, nifty_ema_50, nifty_ema_200 = (
            self.upstox_feed.get_nifty_ema_levels()
        )
        india_vix = self.upstox_feed.get_india_vix()
        daily_candles_map = self.upstox_feed.get_daily_candles_map()
        breadth_50, breadth_200 = compute_smoothed_breadth(daily_candles_map)
        regime = evaluate_market_regime(
            nifty_close=nifty_close,
            nifty_ema_20=nifty_ema_20,
            nifty_ema_50=nifty_ema_50,
            nifty_ema_200=nifty_ema_200,
            india_vix=india_vix,
            breadth_50dma_pct=breadth_50,
            breadth_200dma_pct=breadth_200,
        )
        if regime.regime == 4 or regime.size_throttle <= 0.0:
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
        days_to_earnings = _compute_days_to_earnings(
            item.next_earnings_date, candle_ts.date()
        )
        is_catalyst_day = abs(gap_pct) >= 5.0

        # 2. Mandatory Exchange Hygiene Shield
        hygiene_inp = HygieneInput(
            symbol=item.symbol,
            ltp=close_price,
            avg_daily_volume=int(daily_stats.avg_daily_volume_20),
            is_nifty_200=bool(item.is_nifty_200),
            is_asm_gsm=bool(item.is_asm_gsm),
            is_esm=bool(getattr(item, "is_esm", False)),
            is_t2t=bool(getattr(item, "is_t2t", False)),
            is_frozen=bool(item.is_frozen),
            circuit_band_pct=daily_stats.circuit_band_pct,
            promoter_pledge_pct=getattr(item, "promoter_pledge_pct", None),
            days_to_earnings=days_to_earnings,
            is_catalyst_day=is_catalyst_day,
            sector=getattr(item, "sector", None),
        )
        hygiene = check_exchange_hygiene(hygiene_inp, trade_type="INTRADAY")
        if not hygiene.passed:
            logger.debug("Hygiene rejected %s: %s", item.symbol, hygiene.reasons)
            return None

        # 3. Gate 1: Swing vs Intraday vs Ignore Classifier
        risk_cfg = RiskConfig.from_settings(
            self.settings, current_equity=self._account_equity
        )
        nifty_20_ok = bool(nifty_ema_20 > 0.0 and nifty_close > nifty_ema_20)
        nifty_50_ok = bool(nifty_ema_50 > 0.0 and nifty_close > nifty_ema_50)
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
        is_gap_and_go_candidate = (
            1.5 <= abs(gap_pct) <= 5.0
            and time(9, 25) <= candle_ts.time() <= time(10, 15)
        )
        is_high_conviction_cnc = bool(
            is_catalyst_day
            or (
                daily_stats.sma_50 > daily_stats.sma_150 > daily_stats.sma_200 > 0.0
                and daily_stats.high_52w > 0.0
                and close_price >= 0.85 * daily_stats.high_52w
            )
        )

        snap = MarketSnapshot(
            symbol=item.symbol,
            ltp=close_price,
            adr_pct=float(daily_stats.adr_pct),
            avg_daily_volume=int(daily_stats.avg_daily_volume_20),
            rvol=rvol,
            above_50_dma=above_50_dma,
            above_200_dma=above_200_dma,
            nifty_above_20_ema=nifty_20_ok,
            nifty_above_50_ema=nifty_50_ok,
            days_to_earnings=days_to_earnings,
            is_gap_and_go_candidate=is_gap_and_go_candidate,
            gap_pct=gap_pct,
            market_regime=regime.regime,
            allowed_modes=list(regime.allowed_modes),
            size_throttle=regime.size_throttle,
            cpr_width_pct=(
                float(daily_stats.cpr_width_pct)
                if daily_stats.cpr_width_pct > 0.0
                else None
            ),
            is_narrow_cpr=bool(daily_stats.is_narrow_cpr),
            is_wide_cpr=bool(daily_stats.is_wide_cpr),
            is_catalyst_day=is_catalyst_day,
            is_high_conviction_cnc=is_high_conviction_cnc,
        )

        classification = TradeClassifier(risk_cfg).classify(
            snap, current_time=candle_ts.time()
        )
        if classification.trade_type == TradeType.IGNORE:
            return None

        if classification.trade_type == TradeType.SWING:
            swing_hygiene = check_exchange_hygiene(hygiene_inp, trade_type="SWING")
            fund_ok, fund_reasons = check_fundamental_screen(hygiene_inp)
            if not swing_hygiene.passed or not fund_ok:
                logger.debug(
                    "Swing hygiene/fundamental screen rejected %s: %s",
                    item.symbol,
                    swing_hygiene.reasons or fund_reasons,
                )
                return None

        # 4. Build StrategyContext with multi-timeframe indicators & levels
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

        vwap, vwap_slope, vwap_upper_2sd, vwap_lower_2sd = _compute_session_vwap_metrics(
            frame, candle_ts.date()
        )
        ema_9 = _compute_ema(frame["close"], length=9)
        ema_21 = _compute_ema(frame["close"], length=21)
        rsi_14 = _compute_rsi(frame["close"], length=14)
        volume_ma_20 = _compute_volume_ma(frame["volume"], length=20)
        if volume_ma_20 <= 0.0:
            return None

        volume_ratio = latest_volume / volume_ma_20
        opening_range = self.upstox_feed.get_opening_range(upstox_key)
        orh, orl = opening_range if opening_range is not None else (None, None)

        candles_5m = self._resolve_timeframe_candles(upstox_key, "5m", 5, candles, 80)
        candles_15m = self._resolve_timeframe_candles(upstox_key, "15m", 15, candles, 40)
        daily_candles = list(daily_candles_map.get(upstox_key, []))
        ema_9_5m, ema_21_5m, rsi_14_5m, volume_ratio_5m = _compute_5m_indicators(
            candles_5m
        )
        session_date = candle_ts.date()
        cpr_key = (session_date, upstox_key)
        consumed_virgin_cprs = set(self._consumed_virgin_cprs.get(cpr_key, set()))

        ctx = StrategyContext(
            symbol=item.symbol,
            now_t=candle_ts.time(),
            session_date=session_date,
            candles_1m=candles,
            candles_5m=candles_5m,
            candles_15m=candles_15m,
            daily_candles=daily_candles,
            close_price=close_price,
            open_price=open_price,
            high_price=high_price,
            low_price=low_price,
            latest_volume=latest_volume,
            prior_volume=prior_volume,
            volume_ma_20=volume_ma_20,
            volume_ratio=volume_ratio,
            vwap=vwap,
            vwap_slope=vwap_slope,
            vwap_upper_2sd=vwap_upper_2sd,
            vwap_lower_2sd=vwap_lower_2sd,
            weekly_avwap=(
                float(daily_stats.weekly_avwap)
                if daily_stats.weekly_avwap > 0.0
                else None
            ),
            ema_9=ema_9,
            ema_21=ema_21,
            rsi_14=rsi_14,
            adx_14_5m=_compute_adx(candles_5m, 14),
            adx_14_daily=_compute_adx(daily_candles, 14),
            gap_pct=gap_pct,
            rvol=rvol,
            orh=orh,
            orl=orl,
            pdh=float(daily_stats.pdh) if daily_stats.pdh > 0.0 else None,
            pdl=float(daily_stats.pdl) if daily_stats.pdl > 0.0 else None,
            cpr_pivot=(
                float(daily_stats.cpr_pivot) if daily_stats.cpr_pivot > 0.0 else None
            ),
            cpr_bc=float(daily_stats.cpr_bc) if daily_stats.cpr_bc > 0.0 else None,
            cpr_tc=float(daily_stats.cpr_tc) if daily_stats.cpr_tc > 0.0 else None,
            cpr_width_pct=(
                float(daily_stats.cpr_width_pct)
                if daily_stats.cpr_width_pct > 0.0
                else None
            ),
            is_narrow_cpr=bool(daily_stats.is_narrow_cpr),
            is_wide_cpr=bool(daily_stats.is_wide_cpr),
            virgin_cprs=list(daily_stats.virgin_cprs),
            sma_5=float(daily_stats.sma_5),
            sma_20=float(daily_stats.sma_20),
            ema_20=float(daily_stats.ema_20),
            sma_50=float(daily_stats.sma_50),
            sma_150=float(daily_stats.sma_150),
            sma_200=float(daily_stats.sma_200),
            high_52w=float(daily_stats.high_52w),
            low_52w=float(daily_stats.low_52w),
            atr_14=float(daily_stats.atr_14),
            atr_50=float(daily_stats.atr_50),
            adr_pct=float(daily_stats.adr_pct),
            adr_points=float(daily_stats.adr_points),
            rsi_2=float(daily_stats.rsi_2),
            range_1m_pct=float(daily_stats.range_1m_pct),
            avg_daily_volume_20=int(daily_stats.avg_daily_volume_20),
            feature_flags=get_tier_feature_flags(risk_cfg.account_tier),
            nifty_above_20_ema=nifty_20_ok,
            nifty_above_50_ema=nifty_50_ok,
            ema_9_5m=ema_9_5m,
            ema_21_5m=ema_21_5m,
            rsi_14_5m=rsi_14_5m,
            volume_ratio_5m=volume_ratio_5m,
            consumed_virgin_cprs=consumed_virgin_cprs,
        )

        # 5. Gate 2: Dispatch to modular strategy evaluators
        signal = _dispatch_strategy(classification.trade_type, ctx)
        if signal is None:
            return None

        self._record_consumed_virgin_cpr(cpr_key, ctx, signal)
        self._last_triggered_at[upstox_key] = candle_ts
        reasons = [classification.reason, *signal.reasons]

        return ScannerTrigger(
            symbol=item.symbol,
            isin=item.isin,
            upstox_key=upstox_key,
            groww_symbol=item.groww_symbol,
            side_bias=signal.side_bias,
            trade_type=classification.trade_type.value,  # type: ignore[arg-type]
            strategy_name=signal.strategy_name,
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
            is_episodic_pivot=signal.is_episodic_pivot,
            triggered_at=candle_ts,
            reasons=reasons,
        )
