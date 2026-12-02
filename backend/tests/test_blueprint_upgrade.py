"""Focused unit tests for the unified NSE Trading Agent blueprint modules."""

from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.broker.upstox_feed import UpstoxFeedManager  # noqa: E402
from app.config import (  # noqa: E402
    Settings,
    calculate_groww_round_trip_fee,
    detect_account_tier,
    get_tier_feature_flags,
)
from app.db import IST  # noqa: E402
from app.engine.anti_loss import AntiLossGuard, RiskConfig, TradeType  # noqa: E402
from app.engine.classifier import MarketSnapshot, TradeClassifier  # noqa: E402
from app.engine.hygiene import (  # noqa: E402
    HygieneInput,
    check_exchange_hygiene,
    check_fundamental_screen,
)
from app.engine.regime import compute_smoothed_breadth, evaluate_market_regime  # noqa: E402
from app.engine.strategies import (  # noqa: E402
    StrategyContext,
    evaluate_intraday_cpr_pdh,
    evaluate_intraday_orb_vwap,
    evaluate_swing_darvas,
    evaluate_swing_ep_pead,
    evaluate_swing_pullback,
    evaluate_swing_vcp_sepa,
)
from app.models import Candle, DailyStockStats  # noqa: E402


def test_account_tiers_flags_and_groww_fee_calculator() -> None:
    assert detect_account_tier(2000.0) == "PHASE_1"
    assert detect_account_tier(25000.0) == "PHASE_2"
    assert detect_account_tier(100000.0) == "PHASE_3"

    p1_flags = get_tier_feature_flags("PHASE_1")
    assert p1_flags["CONNORS_RSI2"] is False
    assert p1_flags["BOLLINGER_ZSCORE"] is False
    assert p1_flags["VWAP_2SD_FADE"] is False
    assert p1_flags["CNC_PARTIAL_TRIMS"] is False

    p2_flags = get_tier_feature_flags("PHASE_2")
    assert all(p2_flags.values())

    assert 39.0 <= calculate_groww_round_trip_fee(1900.0, "CNC", 1) <= 40.5
    assert calculate_groww_round_trip_fee(2000.0, "CNC", 2) > 65.0
    assert 13.0 <= calculate_groww_round_trip_fee(4500.0, "MIS", 1) <= 14.0


def test_market_regime_engine_all_four_tiers_and_breadth() -> None:
    r1 = evaluate_market_regime(
        nifty_close=25000.0,
        nifty_ema_20=24800.0,
        nifty_ema_50=24500.0,
        nifty_ema_200=23500.0,
        india_vix=13.2,
        breadth_50dma_pct=68.0,
        breadth_200dma_pct=60.0,
    )
    assert r1.regime == 1
    assert r1.size_throttle == 1.0
    assert "SWING" in r1.allowed_modes

    r2 = evaluate_market_regime(
        nifty_close=24700.0,
        nifty_ema_20=24750.0,
        nifty_ema_50=24500.0,
        nifty_ema_200=23500.0,
        india_vix=17.5,
        breadth_50dma_pct=50.0,
    )
    assert r2.regime == 2
    assert r2.size_throttle == 0.75

    r3 = evaluate_market_regime(
        nifty_close=24400.0,
        nifty_ema_20=24600.0,
        nifty_ema_50=24500.0,
        nifty_ema_200=23500.0,
        india_vix=22.8,
        breadth_50dma_pct=32.0,
    )
    assert r3.regime == 3
    assert r3.allowed_modes == ["INTRADAY"]
    assert r3.size_throttle == 0.5

    r4 = evaluate_market_regime(
        nifty_close=23000.0,
        nifty_ema_20=23400.0,
        nifty_ema_50=23800.0,
        nifty_ema_200=23500.0,
        india_vix=27.0,
        breadth_50dma_pct=18.0,
    )
    assert r4.regime == 4
    assert r4.allowed_modes == ["CASH"]
    assert r4.size_throttle == 0.0

    # Smoothed breadth helper over 60 daily bars
    base_dt = datetime(2026, 9, 1, 9, 15, tzinfo=IST)
    bull_bars = [
        Candle(
            timestamp=base_dt + timedelta(days=i),
            open=100 + i,
            high=102 + i,
            low=99 + i,
            close=101 + i,
            volume=1_000_000,
        )
        for i in range(60)
    ]
    b50, b200 = compute_smoothed_breadth({"NSE_EQ|TEST": bull_bars})
    assert b50 == 100.0
    assert b200 is None


def test_exchange_hygiene_and_fundamental_bank_override() -> None:
    clean = HygieneInput(
        symbol="SBIN",
        ltp=600.0,
        avg_daily_volume=2_000_000,
        circuit_band_pct=20.0,
        promoter_pledge_pct=0.0,
        days_to_earnings=20,
        sector="Banking",
        roe_pct=15.0,
        debt_to_equity=8.0,
        npa_stable_or_improving=True,
    )
    res = check_exchange_hygiene(clean, trade_type="SWING")
    assert res.passed is True
    fund_ok, _ = check_fundamental_screen(clean)
    assert fund_ok is True  # Bank/NBFC override ignores D/E and accepts 15% ROE

    bad_circuit = clean.model_copy(update={"circuit_band_pct": 5.0})
    assert check_exchange_hygiene(bad_circuit).passed is False

    bad_pledge = clean.model_copy(update={"promoter_pledge_pct": 12.5})
    assert check_exchange_hygiene(bad_pledge).passed is False

    bad_earnings = clean.model_copy(update={"days_to_earnings": 2})
    assert check_exchange_hygiene(bad_earnings, trade_type="SWING").passed is False


def test_phase1_classifier_price_band_regime_and_anti_loss_throttle() -> None:
    cfg = RiskConfig.from_settings(Settings(), current_equity=2000.0, use_dynamic_fees=True)
    assert cfg.account_tier == "PHASE_1"
    assert cfg.max_cnc_capital == 1900.0
    assert cfg.max_mis_capital == 4500.0
    assert cfg.max_risk_per_trade == 60.0

    clf = TradeClassifier(cfg)
    # ₹900 stock without high-conviction stays IGNORE in Regime 2; high-conviction CNC is allowed
    snap_expensive = MarketSnapshot(
        symbol="EXPENSIVE",
        ltp=900.0,
        adr_pct=3.5,
        avg_daily_volume=1_000_000,
        rvol=1.5,
        above_50_dma=True,
        above_200_dma=True,
        nifty_above_20_ema=True,
        nifty_above_50_ema=True,
        days_to_earnings=20,
        market_regime=2,
        allowed_modes=["SWING", "INTRADAY"],
        size_throttle=0.75,
        is_high_conviction_cnc=False,
    )
    assert clf.classify(snap_expensive, current_time=time(15, 5)).trade_type == TradeType.IGNORE

    snap_expensive_hc = MarketSnapshot(
        symbol="EXPENSIVE_HC",
        ltp=900.0,
        adr_pct=3.5,
        avg_daily_volume=1_000_000,
        rvol=1.5,
        above_50_dma=True,
        above_200_dma=True,
        nifty_above_20_ema=True,
        nifty_above_50_ema=True,
        days_to_earnings=20,
        market_regime=2,
        allowed_modes=["SWING", "INTRADAY"],
        size_throttle=0.75,
        is_high_conviction_cnc=True,
    )
    hc_res = clf.classify(snap_expensive_hc, current_time=time(15, 5))
    assert hc_res.trade_type == TradeType.SWING
    assert hc_res.max_qty == 2

    # ₹500 stock in 12:30 Midday Freeze is ignored
    snap_mid = MarketSnapshot(
        symbol="MID",
        ltp=500.0,
        adr_pct=2.5,
        avg_daily_volume=1_000_000,
        rvol=2.5,
        above_50_dma=True,
        above_200_dma=True,
        nifty_above_20_ema=True,
        nifty_above_50_ema=True,
        days_to_earnings=20,
        market_regime=1,
    )
    assert clf.classify(snap_mid, current_time=time(12, 30)).trade_type == TradeType.IGNORE

    # PHASE_1 Regime 2 preserves allocated_cap=₹1,900 CNC / ₹4,500 MIS and max_rupee_risk=₹60
    guard_p1 = AntiLossGuard(cfg)
    cnc_cap_r2, cnc_risk_r2 = guard_p1.resolve_throttled_limits(TradeType.SWING, 0.75)
    mis_cap_r2, mis_risk_r2 = guard_p1.resolve_throttled_limits(TradeType.INTRADAY, 0.75)
    assert cnc_cap_r2 == 1900.0
    assert cnc_risk_r2 == 60.0
    assert mis_cap_r2 == 4500.0
    assert mis_risk_r2 == 60.0

    # PHASE_2 (₹50,000) applies size_throttle=0.5 so qty_half < qty_full
    cfg_p2 = RiskConfig.from_settings(Settings(), current_equity=50000.0, use_dynamic_fees=True)
    assert cfg_p2.account_tier == "PHASE_2"
    guard_p2 = AntiLossGuard(cfg_p2)
    ok_full, _, qty_full = guard_p2.validate_proposal(
        TradeType.INTRADAY,
        entry=500.0,
        stop_loss=495.0,
        target=525.0,
        adr_points=12.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
        size_throttle=1.0,
    )
    ok_half, _, qty_half = guard_p2.validate_proposal(
        TradeType.INTRADAY,
        entry=500.0,
        stop_loss=495.0,
        target=525.0,
        adr_points=12.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
        size_throttle=0.5,
    )
    assert ok_full and ok_half
    assert qty_half < qty_full


def test_modular_strategies_vcp_cpr_darvas_and_tier_locks() -> None:
    session_d = date(2026, 12, 1)
    base_ts = datetime(2026, 12, 1, 9, 25, tzinfo=IST)
    bars_1m = [
        Candle(
            timestamp=base_ts + timedelta(minutes=i),
            open=500.0,
            high=501.0,
            low=499.0,
            close=500.5,
            volume=10_000,
        )
        for i in range(10)
    ]

    # 1. VCP SEPA Breakout
    vcp_ctx = StrategyContext(
        symbol="TEST",
        now_t=time(15, 5),
        session_date=session_d,
        candles_1m=bars_1m,
        candles_5m=[],
        candles_15m=[],
        daily_candles=[],
        close_price=505.0,
        open_price=501.0,
        high_price=506.0,
        low_price=500.5,
        latest_volume=30_000,
        prior_volume=10_000,
        volume_ma_20=15_000.0,
        volume_ratio=2.0,
        vwap=502.0,
        ema_9=503.0,
        ema_21=501.0,
        rsi_14=62.0,
        sma_50=480.0,
        sma_150=450.0,
        sma_200=420.0,
        high_52w=530.0,
        low_52w=340.0,
        atr_14=10.0,
        atr_50=14.0,
        range_1m_pct=6.5,
        adr_pct=3.4,
        adr_points=17.0,
        feature_flags=get_tier_feature_flags("PHASE_1"),
    )
    vcp_sig = evaluate_swing_vcp_sepa(vcp_ctx)
    assert vcp_sig is not None and vcp_sig.strategy_name == "VCP SEPA"

    # 2. Connors RSI-2 locked in PHASE_1, unlocked in PHASE_2
    connors_ctx = StrategyContext(
        symbol="TEST",
        now_t=time(15, 10),
        session_date=session_d,
        candles_1m=bars_1m,
        candles_5m=[],
        candles_15m=[],
        daily_candles=[],
        close_price=505.0,
        open_price=501.0,
        high_price=506.0,
        low_price=500.5,
        latest_volume=12_000,
        prior_volume=10_000,
        volume_ma_20=12_000.0,
        volume_ratio=1.0,
        vwap=502.0,
        ema_9=503.0,
        ema_21=501.0,
        rsi_14=42.0,
        sma_200=460.0,
        rsi_2=6.0,
        feature_flags=get_tier_feature_flags("PHASE_1"),
    )
    assert evaluate_swing_pullback(connors_ctx) is None
    connors_ctx.feature_flags = get_tier_feature_flags("PHASE_2")
    connors_sig = evaluate_swing_pullback(connors_ctx)
    assert connors_sig is not None and connors_sig.strategy_name == "Connors RSI-2"

    # 3. Narrow CPR Breakout (blocked on Wide CPR)
    cpr_ctx = StrategyContext(
        symbol="TEST",
        now_t=time(10, 0),
        session_date=session_d,
        candles_1m=bars_1m,
        candles_5m=[],
        candles_15m=[],
        daily_candles=[],
        close_price=504.0,
        open_price=501.0,
        high_price=504.5,
        low_price=500.5,
        latest_volume=30_000,
        prior_volume=10_000,
        volume_ma_20=15_000.0,
        volume_ratio=2.0,
        vwap=502.0,
        ema_9=503.0,
        ema_21=501.5,
        rsi_14=60.0,
        cpr_pivot=501.0,
        cpr_bc=500.5,
        cpr_tc=501.5,
        cpr_width_pct=0.20,
        is_narrow_cpr=True,
        is_wide_cpr=False,
    )
    cpr_sig = evaluate_intraday_cpr_pdh(cpr_ctx)
    assert cpr_sig is not None and cpr_sig.strategy_name == "Narrow CPR Breakout"
    cpr_ctx.is_narrow_cpr = False
    cpr_ctx.is_wide_cpr = True
    assert evaluate_intraday_cpr_pdh(cpr_ctx) is None

    # 4. Darvas Box 52W High
    d_base = datetime(2026, 11, 20, 9, 15, tzinfo=IST)
    daily_bars = [
        Candle(timestamp=d_base + timedelta(days=i), open=490, high=510, low=480, close=500, volume=100_000)
        for i in range(4)
    ]
    darvas_ctx = StrategyContext(
        symbol="TEST",
        now_t=time(15, 10),
        session_date=session_d,
        candles_1m=bars_1m,
        candles_5m=[],
        candles_15m=[],
        daily_candles=daily_bars,
        close_price=512.0,
        open_price=505.0,
        high_price=513.0,
        low_price=504.0,
        latest_volume=30_000,
        prior_volume=10_000,
        volume_ma_20=15_000.0,
        volume_ratio=2.0,
        vwap=508.0,
        ema_9=509.0,
        ema_21=506.0,
        rsi_14=64.0,
        high_52w=520.0,
        feature_flags=get_tier_feature_flags("PHASE_1"),
    )
    darvas_sig = evaluate_swing_darvas(darvas_ctx)
    assert darvas_sig is not None and darvas_sig.strategy_name == "Darvas Box"

    # 5. Episodic Pivot & Wide-CPR 2SD Fade lock
    ep_sig = evaluate_swing_ep_pead(
        StrategyContext(
            symbol="TEST",
            now_t=time(9, 40),
            session_date=session_d,
            candles_1m=bars_1m,
            candles_5m=[],
            candles_15m=[],
            daily_candles=[],
            close_price=525.0,
            open_price=518.0,
            high_price=526.0,
            low_price=517.0,
            latest_volume=50_000,
            prior_volume=20_000,
            volume_ma_20=20_000.0,
            volume_ratio=2.5,
            vwap=520.0,
            ema_9=521.0,
            ema_21=515.0,
            rsi_14=68.0,
            gap_pct=6.2,
            rvol=2.5,
            orh=522.0,
        )
    )
    assert ep_sig is not None and ep_sig.is_episodic_pivot is True

    fade_ctx = StrategyContext(
        symbol="TEST",
        now_t=time(11, 0),
        session_date=session_d,
        candles_1m=bars_1m,
        candles_5m=[],
        candles_15m=[],
        daily_candles=[],
        close_price=510.0,
        open_price=512.0,
        high_price=520.0,
        low_price=509.0,
        latest_volume=8_000,
        prior_volume=12_000,
        volume_ma_20=10_000.0,
        volume_ratio=0.8,
        vwap=500.0,
        vwap_slope=0.0,
        ema_9=505.0,
        ema_21=502.0,
        rsi_14=82.0,
        is_wide_cpr=True,
        adx_14_5m=18.0,
        feature_flags=get_tier_feature_flags("PHASE_1"),
    )
    assert evaluate_intraday_orb_vwap(fade_ctx) is None
    fade_ctx.feature_flags = get_tier_feature_flags("PHASE_2")
    fade_sig = evaluate_intraday_orb_vwap(fade_ctx)
    assert fade_sig is not None and fade_sig.strategy_name == "VWAP 2SD Exhaustion Reversal"


@pytest.mark.asyncio
async def test_upstox_cpr_virgin_cpr_and_mid_session_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feed = UpstoxFeedManager(Settings(upstox_analytics_token="dummy"))
    today_ist = datetime.now(IST).date()
    d0 = datetime.combine(today_ist - timedelta(days=5), time(9, 15), tzinfo=IST)
    daily = [
        Candle(timestamp=d0 + timedelta(days=i), open=500 + i, high=510 + i, low=495 + i, close=505 + i, volume=1_000_000)
        for i in range(4)
    ]
    stats = feed._build_daily_stats("RELIANCE", "NSE_EQ|INE002A01018", daily)
    assert stats.cpr_pivot > 0 and stats.cpr_tc >= stats.cpr_bc
    assert stats.pdh == 513.0 and stats.pdl == 498.0
    assert stats.weekly_avwap > 0

    # Backfill populates ORH/ORL and 1m candles without firing callbacks
    cb = AsyncMock()
    feed.register_candle_callback(cb)
    intraday_bars = [
        Candle(timestamp=datetime.combine(today_ist, time(9, 15), tzinfo=IST) + timedelta(minutes=i), open=500, high=503 if i == 2 else 501, low=497 if i == 1 else 499, close=500.5, volume=1000)
        for i in range(25)
    ]
    monkeypatch.setattr(feed, "fetch_historical_candles", AsyncMock(return_value=intraday_bars))
    count = await feed.backfill_intraday_candles(["NSE_EQ|INE002A01018"])
    assert count == 1
    assert feed.get_opening_range("NSE_EQ|INE002A01018") == (503.0, 497.0)
    assert len(feed.get_candles("NSE_EQ|INE002A01018", "1m", 50)) == 25
    cb.assert_not_awaited()
