"""In-memory scanner radar snapshot (developing setups, NSE 2026 windows, regime & rejections)."""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

from app.broker.holidays import is_nse_trading_day
from app.db import IST, now_ist
from app.engine.anti_loss import RiskConfig
from app.engine.quant_scanner import MIN_BARS_REQUIRED
from app.engine.regime import (
    RegimeAssessment,
    compute_smoothed_breadth,
    evaluate_market_regime,
)
from app.models import (
    Candle,
    DailyStockStats,
    Gate3RejectionRecord,
    RadarCandidate,
    RadarResponse,
    TradeSide,
    TradeTypeStr,
)


def describe_market_window(
    now_t: time, *, is_trading_day: bool, holiday_reason: str | None = None
) -> tuple[str, str, str | None]:
    """Return ``(window_code, window_label, next_window_label)`` for NSE 2026 IST schedule."""
    if not is_trading_day:
        reason = holiday_reason or "Market holiday / weekend"
        return ("CLOSED", f"Market Closed ({reason})", "Opens 09:12 IST next trading day")

    if now_t < time(9, 12):
        return ("PRE_OPEN", "Pre-Market Prep", "Pre-Open Scan starts 09:12 IST")
    if now_t < time(9, 15):
        return (
            "PRE_OPEN_SCAN",
            "Pre-Open Scan (09:12–09:15)",
            "Opening Noise Guard starts 09:15 IST",
        )
    if now_t < time(9, 25):
        return (
            "OPEN_NOISE",
            "Opening Noise Guard (09:15–09:25)",
            "Gap-and-Go opens 09:25 IST",
        )
    if now_t < time(9, 30):
        return (
            "GAP_AND_GO",
            "Gap-and-Go Only (09:25–09:30)",
            "Prime Institutional opens 09:30 IST",
        )
    if now_t <= time(10, 15):
        return (
            "MORNING_ACTIVE",
            "Prime Institutional: Swing + ORB + Gap-and-Go (09:30–10:15)",
            "Prime Intraday continues until 12:00 IST",
        )
    if now_t < time(12, 0):
        return (
            "PRIME_INSTITUTIONAL",
            "Prime Institutional Intraday (10:15–12:00)",
            "Midday Entry Freeze starts 12:00 IST",
        )
    if now_t < time(13, 30):
        return (
            "MIDDAY_FREEZE",
            "Midday Entry Freeze (12:00–13:30)",
            "Afternoon Retests/MIS opens 13:30 IST",
        )
    if now_t <= time(14, 30):
        return (
            "AFTERNOON_MIS",
            "Afternoon Retests & MIS Active (13:30–14:30)",
            "Swing Close opens 15:00 IST",
        )
    if now_t < time(15, 0):
        return (
            "WAIT_SWING",
            "Between Windows (14:30–15:00)",
            "Swing Close opens 15:00 IST",
        )
    if now_t <= time(15, 15):
        return (
            "CLOSING_SWING",
            "Swing Close Active (15:00–15:15)",
            "Post-Entry / EOD closeout at 15:15 IST",
        )
    return ("EOD_CLOSE", "Post-Entry / EOD Closeout (15:15+)", "Next session 09:12 IST")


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
            time(15, 0) <= now_t <= time(15, 15)
        )
    if time(9, 25) <= now_t < time(9, 30):
        return 1.5 <= abs(gap_pct) <= 5.0
    return (time(9, 30) <= now_t < time(12, 0)) or (
        time(13, 30) <= now_t <= time(14, 30)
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
    if time(12, 0) <= now_t < time(13, 30):
        return "Midday Entry Freeze (MIS 13:30 IST)"
    return "Window closed (Next session)"


def _near_level(price: float, level: float | None, tolerance: float = 0.004) -> bool:
    """Return True when price is within `tolerance` relative distance of a key level."""
    if level is None or level <= 0.0 or price <= 0.0:
        return False
    return abs(price - level) / level <= tolerance


def _near_virgin_cpr(ltp: float, stats: DailyStockStats) -> bool:
    """Return True when price is within 0.4% of any untouched Virgin CPR band."""
    for raw_bc, raw_tc in stats.virgin_cprs:
        bc, tc = min(raw_bc, raw_tc), max(raw_bc, raw_tc)
        if bc <= 0.0 or tc <= 0.0:
            continue
        if bc * 0.996 <= ltp <= tc * 1.004:
            return True
    return False


def _infer_likely_setup(
    *,
    now_t: time,
    ltp: float,
    stats: DailyStockStats,
    rvol: float,
    gap_pct: float,
    vwap_dist_pct: float | None,
    regime: RegimeAssessment,
) -> tuple[TradeTypeStr, str, float]:
    """Return ``(likely_trade_type, likely_setup, base_score)`` from cached metrics."""
    above_50 = ltp > stats.sma_50 if stats.sma_50 > 0 else stats.above_50_dma
    above_200 = ltp > stats.sma_200 if stats.sma_200 > 0 else stats.above_200_dma
    swing_allowed = "SWING" in regime.allowed_modes

    # Check Swing affinity
    swing_score = 0.0
    swing_setup = "VCP SEPA"
    if (stats.adr_pct >= 3.0 or abs(gap_pct) >= 5.0) and above_50 and above_200:
        swing_score += 36.0
        if swing_allowed:
            swing_score += 18.0
        if abs(gap_pct) >= 5.0 and rvol >= 1.5:
            swing_setup = "Episodic Pivot"
            swing_score += 24.0
        elif stats.high_52w > 0 and ltp >= 0.95 * stats.high_52w:
            swing_setup = "Darvas Box"
            swing_score += 20.0
        elif stats.sma_50 > stats.sma_150 > stats.sma_200 > 0 and stats.high_52w > 0 and ltp >= 0.75 * stats.high_52w:
            swing_setup = "VCP SEPA"
            swing_score += 18.0
        elif stats.ema_20 > 0 and abs(ltp - stats.ema_20) / stats.ema_20 <= 0.035:
            swing_setup = "20/50 DMA Pullback"
            swing_score += 16.0
        else:
            swing_score += min(18.0, rvol * 7.0)

    # Check Intraday MIS affinity
    mis_score = 0.0
    mis_setup = "ORB" if time(9, 30) <= now_t <= time(10, 30) else "VWAP Pullback"
    if 1.0 <= stats.adr_pct <= 6.0:
        mis_score += 24.0
        mis_score += min(36.0, (rvol / 2.0) * 36.0)
        if 1.5 <= abs(gap_pct) <= 5.0 and now_t <= time(10, 15):
            mis_setup = "Gap-and-Go"
            mis_score += 20.0
        elif _near_virgin_cpr(ltp, stats) and now_t <= time(14, 0):
            mis_setup = "Virgin CPR Reversal"
            mis_score += 20.0
        elif stats.is_narrow_cpr and not stats.is_wide_cpr and now_t <= time(11, 30):
            mis_setup = "Narrow CPR Breakout"
            mis_score += 19.0
        elif _near_level(ltp, stats.pdh) or _near_level(ltp, stats.pdl):
            mis_setup = "PDH/PDL"
            mis_score += 18.0
        elif vwap_dist_pct is not None:
            abs_vwap = abs(vwap_dist_pct)
            if abs_vwap <= 0.45:
                mis_setup = "VWAP Pullback"
                mis_score += 17.0
            else:
                mis_score += max(0.0, 12.0 - abs_vwap * 5.0)

    if swing_allowed and swing_score > mis_score and swing_score > 0:
        return ("SWING", swing_setup, swing_score)
    return ("INTRADAY", mis_setup, mis_score)


def _infer_likely_side(
    *,
    ltp: float,
    stats: DailyStockStats,
    candles: list[Candle],
    likely_trade_type: TradeTypeStr,
    likely_setup: str,
    gap_pct: float,
    vwap_dist_pct: float | None,
) -> TradeSide:
    """Infer directional bias (BUY/SELL) for a developing radar candidate."""
    if likely_trade_type == "SWING":
        return "BUY"

    if likely_setup == "Exhaustion Reversal" and vwap_dist_pct is not None:
        return "SELL" if vwap_dist_pct > 0 else "BUY"

    if vwap_dist_pct is not None and abs(vwap_dist_pct) > 0.05:
        return "BUY" if vwap_dist_pct > 0 else "SELL"

    if len(candles) >= 21:
        closes = [float(c.close) for c in candles[-40:]]
        alpha_9, alpha_21 = 2.0 / 10.0, 2.0 / 22.0
        ema_9 = sum(closes[:9]) / 9.0
        for p in closes[9:]:
            ema_9 = p * alpha_9 + ema_9 * (1.0 - alpha_9)
        ema_21 = sum(closes[:21]) / 21.0
        for p in closes[21:]:
            ema_21 = p * alpha_21 + ema_21 * (1.0 - alpha_21)
        if ema_9 != ema_21:
            return "BUY" if ema_9 > ema_21 else "SELL"

    if abs(gap_pct) >= 0.2:
        return "BUY" if gap_pct > 0 else "SELL"
    if stats.prev_close > 0:
        return "BUY" if ltp >= stats.prev_close else "SELL"
    return "BUY"


def _resolve_blocker(
    *,
    is_trading_day: bool,
    now_t: time,
    bars_1m: int,
    ltp: float,
    stats: DailyStockStats,
    likely_trade_type: TradeTypeStr,
    likely_setup: str,
    gap_pct: float,
    rvol: float,
    vwap_dist_pct: float | None,
    regime: RegimeAssessment,
    risk_cfg: RiskConfig,
) -> str:
    """Return the single clearest reason a developing candidate has not triggered yet."""
    if not is_trading_day:
        return "Market closed"
    if regime.regime == 4:
        return "Regime 4: Cash Preservation"
    if bars_1m < MIN_BARS_REQUIRED:
        return f"Warming up ({bars_1m}/{MIN_BARS_REQUIRED} bars)"
    if likely_trade_type == "SWING" and "SWING" not in regime.allowed_modes:
        return f"Swing blocked (Regime {regime.regime})"
    if not _is_window_open_for(now_t, likely_trade_type, gap_pct):
        return _next_window_hint(now_t, likely_trade_type)
    if (
        likely_trade_type == "SWING"
        and risk_cfg.account_tier == "PHASE_1"
        and ltp > risk_cfg.cnc_max_price
    ):
        return f"Above Phase-1 CNC cap (₹{risk_cfg.cnc_max_price:.0f})"
    if likely_trade_type == "INTRADAY":
        if stats.is_wide_cpr and likely_setup in ("Narrow CPR Breakout", "ORB"):
            return "Wide CPR (>0.50%): chop risk"
        req_rvol = 2.0 if likely_setup == "ORB" else 1.5
        if rvol < req_rvol:
            return f"RVOL {rvol:.2f}x / {req_rvol:.1f}x"
    if vwap_dist_pct is not None and abs(vwap_dist_pct) > 0.35:
        return f"VWAP dist {vwap_dist_pct:+.2f}%"
    return "Awaiting 1m trigger bar"


def _evaluate_radar_regime(upstox_feed: Any) -> tuple[RegimeAssessment, bool, bool]:
    """Compute current MarketRegimeAssessment and Nifty 20/50 EMA flags from feed cache."""
    if upstox_feed is None:
        regime = evaluate_market_regime(
            nifty_close=0.0, nifty_ema_20=0.0, nifty_ema_50=0.0, nifty_ema_200=0.0
        )
        return regime, False, False

    nifty_close, ema_20, ema_50, ema_200 = (
        upstox_feed.get_nifty_ema_levels()
        if hasattr(upstox_feed, "get_nifty_ema_levels")
        else (0.0, 0.0, 0.0, 0.0)
    )
    india_vix = (
        upstox_feed.get_india_vix() if hasattr(upstox_feed, "get_india_vix") else None
    )
    daily_map = (
        upstox_feed.get_daily_candles_map()
        if hasattr(upstox_feed, "get_daily_candles_map")
        else {}
    )
    breadth_50, breadth_200 = compute_smoothed_breadth(daily_map)
    regime = evaluate_market_regime(
        nifty_close=float(nifty_close),
        nifty_ema_20=float(ema_20),
        nifty_ema_50=float(ema_50),
        nifty_ema_200=float(ema_200),
        india_vix=india_vix,
        breadth_50dma_pct=breadth_50,
        breadth_200dma_pct=breadth_200,
    )
    nifty_20, nifty_50 = (
        upstox_feed.get_nifty_regime()
        if hasattr(upstox_feed, "get_nifty_regime")
        else (bool(ema_20 > 0 and nifty_close > ema_20), bool(ema_50 > 0 and nifty_close > ema_50))
    )
    return regime, bool(nifty_20), bool(nifty_50)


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

    regime, nifty_20, nifty_50 = _evaluate_radar_regime(upstox_feed)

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

    scanner_equity = getattr(scanner, "_account_equity", None) if scanner is not None else None
    risk_cfg = RiskConfig.from_settings(settings, current_equity=scanner_equity)
    candidates: list[RadarCandidate] = []
    warmed_up_count = 0

    for upstox_key, symbol in screened_map.items():
        if upstox_feed is None:
            continue
        candles = list(upstox_feed.get_candles(upstox_key, interval="1m", limit=400))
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
        if (
            stats.avg_daily_volume_20 > 0
            and stats.avg_daily_volume_20 < risk_cfg.min_avg_volume
        ):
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
            regime=regime,
        )
        if base_score <= 0:
            continue

        warmup_bonus = min(15.0, (bars_1m / MIN_BARS_REQUIRED) * 15.0)
        readiness_score = round(min(99.0, base_score + warmup_bonus), 1)
        blocker = _resolve_blocker(
            is_trading_day=is_trading,
            now_t=now_t,
            bars_1m=bars_1m,
            ltp=ltp,
            stats=stats,
            likely_trade_type=likely_type,
            likely_setup=likely_setup,
            gap_pct=gap_pct,
            rvol=rvol,
            vwap_dist_pct=vwap_dist_pct,
            regime=regime,
            risk_cfg=risk_cfg,
        )

        likely_side = _infer_likely_side(
            ltp=ltp,
            stats=stats,
            candles=candles,
            likely_trade_type=likely_type,
            likely_setup=likely_setup,
            gap_pct=gap_pct,
            vwap_dist_pct=vwap_dist_pct,
        )

        candidates.append(
            RadarCandidate(
                symbol=symbol,
                upstox_key=upstox_key,
                ltp=round(ltp, 2),
                likely_side=likely_side,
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
        pipeline.get_recent_rejections(limit=20)
        if pipeline is not None and hasattr(pipeline, "get_recent_rejections")
        else []
    )
    gate_counts: dict[str, int] = (
        dict(pipeline.get_daily_gate_counts())
        if pipeline is not None and hasattr(pipeline, "get_daily_gate_counts")
        else {}
    )

    return RadarResponse(
        market_open_day=is_trading,
        holiday_reason=holiday_reason if not is_trading else None,
        window_code=window_code,
        window_label=window_label,
        next_window_label=next_window_label,
        nifty_above_20_ema=nifty_20,
        nifty_above_50_ema=nifty_50,
        screened_count=len(screened_map),
        warmed_up_count=warmed_up_count,
        screened_symbols=sorted(set(screened_map.values())),
        candidates=candidates[: max(1, max_candidates)],
        recent_rejections=rejections,
        gate_counts=gate_counts,
        account_tier=risk_cfg.account_tier,
        market_regime=regime.regime,
        regime_label=regime.label,
        size_throttle=regime.size_throttle,
        india_vix=regime.india_vix,
        timestamp_ist=now_dt.isoformat(),
    )
