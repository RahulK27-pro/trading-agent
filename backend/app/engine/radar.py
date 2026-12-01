"""In-memory scanner radar snapshot (developing setups, active windows, Gate-3 rejections)."""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

from app.broker.holidays import is_nse_trading_day
from app.db import IST, now_ist
from app.engine.classifier import RiskConfig
from app.engine.quant_scanner import MIN_BARS_REQUIRED
from app.models import (
    Candle,
    DailyStockStats,
    Gate3RejectionRecord,
    RadarCandidate,
    RadarResponse,
    TradeTypeStr,
)


def describe_market_window(
    now_t: time, *, is_trading_day: bool, holiday_reason: str | None = None
) -> tuple[str, str, str | None]:
    """Return ``(window_code, window_label, next_window_label)`` for IST time."""
    if not is_trading_day:
        reason = holiday_reason or "Market holiday / weekend"
        return ("CLOSED", f"Market Closed ({reason})", "Opens 09:15 IST next trading day")

    if now_t < time(9, 15):
        return ("PRE_OPEN", "Pre-Market Prep", "Gap-and-Go opens 09:25 IST")
    if now_t < time(9, 25):
        return ("OPEN_NOISE", "Opening Noise Guard (09:15–09:25)", "Gap-and-Go opens 09:25 IST")
    if now_t < time(9, 30):
        return ("GAP_AND_GO", "Gap-and-Go Only (09:25–09:30)", "Swing & ORB open 09:30 IST")
    if now_t <= time(10, 15):
        return ("MORNING_ACTIVE", "Swing + ORB + Gap-and-Go Active", "Intraday MIS continues until 12:00 IST")
    if now_t <= time(12, 0):
        return ("MORNING_MIS", "Intraday MIS Active (10:15–12:00)", "Midday pause starts 12:00 IST")
    if now_t < time(14, 0):
        return ("MIDDAY_PAUSE", "Midday Pause (12:00–14:00)", "Afternoon MIS opens 14:00 IST")
    if now_t <= time(14, 30):
        return ("AFTERNOON_MIS", "Afternoon MIS Active (14:00–14:30)", "Closing Swing opens 15:00 IST")
    if now_t < time(15, 0):
        return ("WAIT_SWING", "Between Windows (14:30–15:00)", "Closing CNC Swing opens 15:00 IST")
    if now_t <= time(15, 20):
        return ("CLOSING_SWING", "Closing CNC Swing Active (15:00–15:20)", "MIS square-off / EOD closeout")
    return ("EOD_CLOSE", "Post-Entry Cutoff (15:20+)", "Next session 09:15 IST")


def _compute_intraday_vwap(candles: list[Candle], current_date: Any) -> float | None:
    """Compute session VWAP from cached 1m candles for ``current_date``."""
    session_bars = [
        c
        for c in candles
        if (
            c.timestamp.astimezone(IST).date()
            if c.timestamp.tzinfo
            else c.timestamp.date()
        )
        == current_date
    ]
    bars = session_bars if session_bars else candles
    if not bars:
        return None
    total_vol = sum(max(0, int(b.volume)) for b in bars)
    if total_vol <= 0:
        return sum((b.high + b.low + b.close) / 3.0 for b in bars) / len(bars)
    return (
        sum(((b.high + b.low + b.close) / 3.0) * max(0, int(b.volume)) for b in bars)
        / total_vol
    )


def _is_window_open_for(now_t: time, trade_type: TradeTypeStr, gap_pct: float) -> bool:
    """Check whether Gate 1 permits ``trade_type`` at ``now_t``."""
    if trade_type == "SWING":
        return (time(9, 30) <= now_t <= time(10, 15)) or (
            time(15, 0) <= now_t <= time(15, 20)
        )
    if time(9, 25) <= now_t < time(9, 30):
        return 2.0 <= abs(gap_pct) <= 5.0
    return (time(9, 30) <= now_t <= time(12, 0)) or (
        time(14, 0) <= now_t <= time(14, 30)
    )


def _next_window_hint(now_t: time, trade_type: TradeTypeStr) -> str:
    """Return short next-window hint for blocked candidates."""
    if trade_type == "SWING":
        if now_t < time(9, 30):
            return "Window closed (Swing 09:30 IST)"
        if now_t < time(15, 0):
            return "Window closed (Swing 15:00 IST)"
        return "Window closed (Next session)"
    if now_t < time(9, 30):
        return "Window closed (MIS 09:30 IST)"
    if now_t < time(14, 0):
        return "Window closed (MIS 14:00 IST)"
    return "Window closed (Next session)"


def _infer_likely_setup(
    *,
    now_t: time,
    ltp: float,
    stats: DailyStockStats,
    rvol: float,
    gap_pct: float,
    vwap_dist_pct: float | None,
    nifty_bullish: bool,
) -> tuple[TradeTypeStr, str, float]:
    """Return ``(likely_trade_type, likely_setup, base_score)`` from cached metrics."""
    above_50 = ltp > stats.sma_50 if stats.sma_50 > 0 else stats.above_50_dma
    above_200 = ltp > stats.sma_200 if stats.sma_200 > 0 else stats.above_200_dma

    # Check Swing affinity
    swing_score = 0.0
    swing_setup = "Qullamaggie Momentum"
    if stats.adr_pct >= 3.0 and above_50 and above_200:
        swing_score += 38.0
        if nifty_bullish:
            swing_score += 18.0
        if abs(gap_pct) >= 5.0 and rvol >= 1.5:
            swing_setup = "Episodic Pivot"
            swing_score += 22.0
        elif stats.rsi_2 < 15.0:
            swing_setup = "Connors RSI-2"
            swing_score += 20.0
        elif stats.ema_20 > 0 and abs(ltp - stats.ema_20) / stats.ema_20 <= 0.035:
            swing_setup = "Minervini SEPA Pullback"
            swing_score += 18.0
        else:
            swing_score += min(20.0, rvol * 8.0)

    # Check Intraday MIS affinity
    mis_score = 0.0
    mis_setup = (
        "ORB"
        if time(9, 30) <= now_t <= time(10, 30)
        else "Institutional VWAP Pullback"
    )
    if 1.5 <= stats.adr_pct <= 4.0:
        mis_score += 26.0
        mis_score += min(36.0, (rvol / 2.0) * 36.0)
        if 2.0 <= abs(gap_pct) <= 5.0 and now_t <= time(10, 15):
            mis_setup = "Gap-and-Go"
            mis_score += 18.0
        elif vwap_dist_pct is not None:
            abs_vwap = abs(vwap_dist_pct)
            if abs_vwap <= 0.45:
                mis_setup = "Institutional VWAP Pullback"
                mis_score += 18.0
            elif abs_vwap >= 1.2:
                mis_setup = "Exhaustion Reversal"
                mis_score += 14.0
            else:
                mis_score += max(0.0, 12.0 - abs_vwap * 6.0)

    if swing_score > mis_score and swing_score > 0:
        return ("SWING", swing_setup, swing_score)
    return ("INTRADAY", mis_setup, mis_score)


def _resolve_blocker(
    *,
    is_trading_day: bool,
    now_t: time,
    bars_1m: int,
    likely_trade_type: TradeTypeStr,
    gap_pct: float,
    rvol: float,
    nifty_bullish: bool,
    vwap_dist_pct: float | None,
) -> str:
    """Return the single clearest reason a developing candidate has not triggered yet."""
    if not is_trading_day:
        return "Market closed"
    if bars_1m < MIN_BARS_REQUIRED:
        return f"Warming up ({bars_1m}/{MIN_BARS_REQUIRED} bars)"
    if not _is_window_open_for(now_t, likely_trade_type, gap_pct):
        return _next_window_hint(now_t, likely_trade_type)
    if likely_trade_type == "SWING" and not nifty_bullish:
        return "Nifty below 20/50 EMA"
    if likely_trade_type == "INTRADAY" and rvol < 2.0:
        return f"RVOL {rvol:.2f}x / 2.0x"
    if vwap_dist_pct is not None and abs(vwap_dist_pct) > 0.35:
        return f"VWAP dist {vwap_dist_pct:+.2f}%"
    return "Awaiting 1m trigger bar"


def build_radar_snapshot(
    *,
    settings: Any,
    scheduler: Any,
    upstox_feed: Any,
    scanner: Any = None,
    pipeline: Any = None,
    current_ist: datetime | None = None,
    max_candidates: int = 8,
) -> RadarResponse:
    """Build a zero-API-cost radar snapshot from cached in-memory backend state."""
    now_dt = current_ist or now_ist()
    now_t = now_dt.time()
    is_trading, holiday_reason = is_nse_trading_day(now_dt.date(), fetch_remote=False)
    window_code, window_label, next_window_label = describe_market_window(
        now_t, is_trading_day=is_trading, holiday_reason=holiday_reason
    )

    nifty_20, nifty_50 = (
        upstox_feed.get_nifty_regime() if upstox_feed is not None else (False, False)
    )
    nifty_bullish = bool(nifty_20 and nifty_50)

    screened_map: dict[str, str] = {}
    if scheduler is not None:
        raw_map = getattr(scheduler, "_screened_symbol_map", None) or {}
        if isinstance(raw_map, dict):
            screened_map = {str(k): str(v) for k, v in raw_map.items() if k and v}

    if not screened_map and scanner is not None:
        wl_map = getattr(scanner, "_watchlist_by_key", None) or {}
        if isinstance(wl_map, dict):
            for key, item in list(wl_map.items())[:80]:
                sym = getattr(item, "symbol", None)
                if key and sym:
                    screened_map[str(key)] = str(sym)

    risk_cfg = RiskConfig.from_settings(settings)
    candidates: list[RadarCandidate] = []
    warmed_up_count = 0

    for upstox_key, symbol in screened_map.items():
        if upstox_feed is None:
            continue
        candles = list(upstox_feed.get_candles(upstox_key, interval="1m", limit=120))
        bars_1m = len(candles)
        if bars_1m >= MIN_BARS_REQUIRED:
            warmed_up_count += 1

        stats: DailyStockStats | None = upstox_feed.get_daily_stats(upstox_key)
        cached_ltp = getattr(upstox_feed, "_latest_ltp", {}).get(upstox_key)
        ltp = float(cached_ltp) if cached_ltp else float(stats.ltp if stats else 0.0)
        if stats is None or ltp <= 0:
            continue

        if not (risk_cfg.min_price <= ltp <= risk_cfg.max_price):
            continue
        if stats.avg_daily_volume_20 > 0 and stats.avg_daily_volume_20 < risk_cfg.min_avg_volume:
            continue
        if stats.adr_pct < 1.0 or stats.adr_pct > 8.0:
            continue

        rvol = float(upstox_feed.get_intraday_rvol(upstox_key, now_dt))
        gap_pct = float(upstox_feed.get_gap_pct(upstox_key))
        vwap = _compute_intraday_vwap(candles, now_dt.date())
        vwap_dist_pct = (
            ((ltp - vwap) / vwap) * 100.0 if vwap is not None and vwap > 0 else None
        )

        likely_type, likely_setup, base_score = _infer_likely_setup(
            now_t=now_t,
            ltp=ltp,
            stats=stats,
            rvol=rvol,
            gap_pct=gap_pct,
            vwap_dist_pct=vwap_dist_pct,
            nifty_bullish=nifty_bullish,
        )
        if base_score <= 0:
            continue

        warmup_bonus = min(15.0, (bars_1m / MIN_BARS_REQUIRED) * 15.0)
        readiness_score = round(min(99.0, base_score + warmup_bonus), 1)
        blocker = _resolve_blocker(
            is_trading_day=is_trading,
            now_t=now_t,
            bars_1m=bars_1m,
            likely_trade_type=likely_type,
            gap_pct=gap_pct,
            rvol=rvol,
            nifty_bullish=nifty_bullish,
            vwap_dist_pct=vwap_dist_pct,
        )

        candidates.append(
            RadarCandidate(
                symbol=symbol,
                upstox_key=upstox_key,
                ltp=round(ltp, 2),
                likely_trade_type=likely_type,
                likely_setup=likely_setup,
                readiness_score=readiness_score,
                rvol=round(rvol, 2),
                adr_pct=round(float(stats.adr_pct), 2),
                gap_pct=round(gap_pct, 2),
                vwap=round(vwap, 2) if vwap is not None else None,
                vwap_dist_pct=(
                    round(vwap_dist_pct, 2) if vwap_dist_pct is not None else None
                ),
                bars_1m=bars_1m,
                min_bars_required=MIN_BARS_REQUIRED,
                blocker=blocker,
            )
        )

    candidates.sort(key=lambda c: c.readiness_score, reverse=True)
    rejections: list[Gate3RejectionRecord] = (
        pipeline.get_recent_rejections(limit=10)
        if pipeline is not None and hasattr(pipeline, "get_recent_rejections")
        else []
    )

    return RadarResponse(
        market_open_day=is_trading,
        holiday_reason=holiday_reason if not is_trading else None,
        window_code=window_code,
        window_label=window_label,
        next_window_label=next_window_label,
        nifty_above_20_ema=bool(nifty_20),
        nifty_above_50_ema=bool(nifty_50),
        screened_count=len(screened_map),
        warmed_up_count=warmed_up_count,
        screened_symbols=sorted(set(screened_map.values())),
        candidates=candidates[:max(1, max_candidates)],
        recent_rejections=rejections,
        timestamp_ist=now_dt.isoformat(),
    )
