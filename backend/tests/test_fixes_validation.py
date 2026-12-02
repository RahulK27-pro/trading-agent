"""Regression and replay validation tests for all system fixes."""

from __future__ import annotations

import copy
import sys
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.broker.groww_exec import GrowwExecutor  # noqa: E402
from app.broker.upstox_feed import (  # noqa: E402
    INDIA_VIX_KEY,
    NIFTY_50_KEY,
    UpstoxFeedManager,
)
from app.config import Settings  # noqa: E402
from app.db import IST  # noqa: E402
from app.engine.agents import MultiAgentPipeline  # noqa: E402
from app.engine.anti_loss import AntiLossGuard, RiskConfig, TradeType  # noqa: E402
from app.engine.quant_scanner import QuantScanner  # noqa: E402
from app.engine.regime import evaluate_market_regime  # noqa: E402
from app.engine.strategies import (  # noqa: E402
    StrategyContext,
    evaluate_intraday_cpr_pdh,
    evaluate_intraday_orb_vwap,
    evaluate_swing_darvas,
    evaluate_swing_vcp_sepa,
)
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    Candle,
    DailyStockStats,
    TechnicalPrediction,
    WatchlistItem,
)
from app.scheduler import MarketScheduler  # noqa: E402


# ---------------------------------------------------------------------------
# Minimal in-memory MockSupabaseClient (isolated to this test module)
# ---------------------------------------------------------------------------


@dataclass
class _MockResponse:
    data: list[dict[str, Any]]
    count: int | None = None


class _MockQuery:
    def __init__(self, store: _MockSupabase, table_name: str) -> None:
        self._store = store
        self._table_name = table_name
        self._op = "select"
        self._columns = "*"
        self._count_mode: str | None = None
        self._payload: Any = None
        self._on_conflict: str | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._order_by: tuple[str, bool] | None = None
        self._limit_count: int | None = None

    def select(self, columns: str = "*", count: str | None = None) -> _MockQuery:
        self._op = "select"
        self._columns = columns
        self._count_mode = count
        return self

    def insert(self, payload: dict[str, Any] | list[dict[str, Any]]) -> _MockQuery:
        self._op = "insert"
        self._payload = payload
        return self

    def upsert(
        self,
        payload: dict[str, Any] | list[dict[str, Any]],
        on_conflict: str | None = None,
    ) -> _MockQuery:
        self._op = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def update(self, payload: dict[str, Any]) -> _MockQuery:
        self._op = "update"
        self._payload = payload
        return self

    def eq(self, column: str, value: Any) -> _MockQuery:
        self._filters.append(("eq", column, value))
        return self

    def neq(self, column: str, value: Any) -> _MockQuery:
        self._filters.append(("neq", column, value))
        return self

    def gte(self, column: str, value: Any) -> _MockQuery:
        self._filters.append(("gte", column, value))
        return self

    def order(self, column: str, desc: bool = False) -> _MockQuery:
        self._order_by = (column, desc)
        return self

    def limit(self, count: int) -> _MockQuery:
        self._limit_count = count
        return self

    def matches(self, row: dict[str, Any]) -> bool:
        for op, col, expected in self._filters:
            actual = row.get(col)
            if op == "eq" and actual != expected:
                return False
            if op == "neq" and actual == expected:
                return False
            if op == "gte" and (actual is None or actual < expected):
                return False
        return True

    def project(self, row: dict[str, Any]) -> dict[str, Any]:
        if self._columns.strip() == "*":
            return copy.deepcopy(row)
        cols = [c.strip() for c in self._columns.split(",") if c.strip()]
        return {col: copy.deepcopy(row.get(col)) for col in cols}

    def execute(self) -> _MockResponse:
        return self._store.execute(self)


class _MockSupabase:
    """Thread-safe in-memory Supabase stub for scheduler/pipeline tests."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        now_iso = datetime.now(timezone.utc).isoformat()
        self.tables: dict[str, list[dict[str, Any]]] = {
            "watchlist": [],
            "trade_proposals": [],
            "executed_trades": [],
            "system_state": [
                {
                    "id": "default",
                    "trading_mode": "ACTIVE",
                    "paused_reason": None,
                    "account_equity": 2000.0,
                    "peak_equity": 2000.0,
                    "last_close_equity": 2000.0,
                    "daily_realized_pnl": 0.0,
                    "consecutive_losses": 0,
                    "daily_swing_entries": 0,
                    "daily_intraday_entries": 0,
                    "last_trading_date": None,
                    "updated_at": now_iso,
                }
            ],
        }

    def table(self, name: str) -> _MockQuery:
        with self._lock:
            self.tables.setdefault(name, [])
        return _MockQuery(self, name)

    def execute(self, query: _MockQuery) -> _MockResponse:
        with self._lock:
            rows = self.tables.setdefault(query._table_name, [])
            now_iso = datetime.now(timezone.utc).isoformat()

            if query._op == "insert":
                items = (
                    query._payload
                    if isinstance(query._payload, list)
                    else [query._payload]
                )
                inserted: list[dict[str, Any]] = []
                for item in items:
                    row = copy.deepcopy(item)
                    row.setdefault("id", str(uuid4()))
                    if query._table_name == "watchlist":
                        row.setdefault("exchange", "NSE")
                        row.setdefault("is_active", True)
                        row.setdefault("is_nifty_200", True)
                        row.setdefault("is_asm_gsm", False)
                        row.setdefault("is_frozen", False)
                        row.setdefault("created_at", now_iso)
                        row.setdefault("updated_at", now_iso)
                    rows.append(row)
                    inserted.append(copy.deepcopy(row))
                return _MockResponse(data=inserted)

            if query._op == "update":
                updated: list[dict[str, Any]] = []
                for row in rows:
                    if query.matches(row):
                        row.update(copy.deepcopy(query._payload))
                        if query._table_name in ("watchlist", "system_state"):
                            row["updated_at"] = now_iso
                        updated.append(copy.deepcopy(row))
                return _MockResponse(data=updated)

            if query._op == "upsert":
                items = (
                    query._payload
                    if isinstance(query._payload, list)
                    else [query._payload]
                )
                conflict_cols = [
                    c.strip()
                    for c in (query._on_conflict or "id").split(",")
                    if c.strip()
                ]
                upserted: list[dict[str, Any]] = []
                for item in items:
                    existing = next(
                        (
                            r
                            for r in rows
                            if conflict_cols
                            and all(r.get(c) == item.get(c) for c in conflict_cols)
                        ),
                        None,
                    )
                    if existing is not None:
                        existing.update(copy.deepcopy(item))
                        existing["updated_at"] = now_iso
                        upserted.append(copy.deepcopy(existing))
                    else:
                        row = copy.deepcopy(item)
                        row.setdefault("id", str(uuid4()))
                        row.setdefault("updated_at", now_iso)
                        rows.append(row)
                        upserted.append(copy.deepcopy(row))
                return _MockResponse(data=upserted)

            matched = [row for row in rows if query.matches(row)]
            count = len(matched) if query._count_mode == "exact" else None
            if query._order_by is not None:
                col, desc = query._order_by
                matched.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=desc)
            if query._limit_count is not None:
                matched = matched[: max(0, query._limit_count)]
            return _MockResponse(
                data=[query.project(r) for r in matched],
                count=count,
            )


def _seed_bullish_nifty(feed: UpstoxFeedManager, vix: float = 14.0) -> None:
    """Seed Nifty 50 and India VIX in UpstoxFeedManager for Regime 1 tests."""
    feed._daily_stats[NIFTY_50_KEY] = DailyStockStats(
        symbol="NIFTY 50",
        upstox_key=NIFTY_50_KEY,
        ltp=25000.0,
        prev_close=24900.0,
        ema_20=24800.0,
        sma_50=24500.0,
        ema_200=23500.0,
    )
    feed._latest_ltp[NIFTY_50_KEY] = 25000.0
    feed._india_vix = vix
    feed._latest_ltp[INDIA_VIX_KEY] = vix


def _make_settings(**overrides: Any) -> Settings:
    """Create isolated test Settings without live API tokens."""
    defaults: dict[str, Any] = {
        "paper_trading": True,
        "api_bearer_token": "test-secret",
        "telegram_bot_token": "",
        "telegram_allowed_user_id": 0,
        "upstox_analytics_token": "",
        "groww_api_key": "",
        "groww_totp_secret": "",
        "gemini_api_key": "",
        "supabase_url": "",
        "supabase_service_key": "",
        "cooldown_minutes": 15,
    }
    defaults.update(overrides)
    return Settings(**defaults)


# ---------------------------------------------------------------------------
# Scenario 1: Phase-1 Regime 2 Swing Replay (MOTHERSON & LENSKART)
# ---------------------------------------------------------------------------


def test_phase1_regime2_swing_replay_motherson_and_lenskart() -> None:
    """Verify Regime 2 (VIX=16.1, throttle=0.75) resolves Phase-1 Swing deadlock."""
    regime = evaluate_market_regime(
        nifty_close=24700.0,
        nifty_ema_20=24750.0,
        nifty_ema_50=24500.0,
        nifty_ema_200=23500.0,
        india_vix=16.1,
        breadth_50dma_pct=52.0,
    )
    assert regime.regime == 2
    assert regime.size_throttle == 0.75
    assert "SWING" in regime.allowed_modes

    cfg = RiskConfig.from_settings(
        Settings(), current_equity=2000.0, use_dynamic_fees=True
    )
    guard = AntiLossGuard(cfg)

    # LENSKART: ₹724 entry, +13.5% target (₹821.74), ₹712 SL (₹12 risk/share <= ADR 25)
    lenskart_target = round(724.0 * 1.135, 2)
    ok_lk, reason_lk, qty_lk = guard.validate_proposal(
        TradeType.SWING,
        entry=724.0,
        stop_loss=712.0,
        target=lenskart_target,
        adr_points=25.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
        size_throttle=regime.size_throttle,
    )
    assert ok_lk is True, reason_lk
    assert qty_lk == 2
    lk_metrics = guard.compute_metrics(
        TradeType.SWING,
        entry=724.0,
        stop_loss=712.0,
        target=lenskart_target,
        qty=qty_lk,
    )
    assert lk_metrics["fee"] <= 0.20 * lk_metrics["gross_profit"]
    assert lk_metrics["net_rr"] >= 2.5

    # MOTHERSON: ₹167.5 entry, +12% target (₹187.60), ₹164.5 SL (₹3 risk/share <= ADR 5.5)
    motherson_target = round(167.5 * 1.12, 2)
    ok_ms, reason_ms, qty_ms = guard.validate_proposal(
        TradeType.SWING,
        entry=167.5,
        stop_loss=164.5,
        target=motherson_target,
        adr_points=5.5,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
        size_throttle=regime.size_throttle,
    )
    assert ok_ms is True, reason_ms
    assert qty_ms == 11
    ms_metrics = guard.compute_metrics(
        TradeType.SWING,
        entry=167.5,
        stop_loss=164.5,
        target=motherson_target,
        qty=qty_ms,
    )
    assert ms_metrics["fee"] <= 0.20 * ms_metrics["gross_profit"]
    assert ms_metrics["net_rr"] >= 2.5

    # Regime 4 (size_throttle=0.0) must still hard-reject
    ok_r4, reason_r4, qty_r4 = guard.validate_proposal(
        TradeType.SWING,
        entry=167.5,
        stop_loss=164.5,
        target=motherson_target,
        adr_points=5.5,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
        size_throttle=0.0,
    )
    assert ok_r4 is False
    assert qty_r4 == 0
    assert "Regime 4" in reason_r4


# ---------------------------------------------------------------------------
# Scenario 2: Full-Day Session VWAP, 400-Bar Retention & 15m Resampling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_day_session_vwap_400_bars_and_15m_resampling() -> None:
    """Verify 260-bar retention, true 15m resampling, and full-day session VWAP."""
    settings = _make_settings()
    feed = UpstoxFeedManager(settings)
    scanner = QuantScanner(settings, feed)
    _seed_bullish_nifty(feed, vix=13.5)

    key = "NSE_EQ|INE999A01018"
    scanner.seed_watchlist(
        [
            WatchlistItem(
                id="wl-1",
                symbol="TESTVWAP",
                isin="INE999A01018",
                upstox_key=key,
                groww_symbol="NSE-TESTVWAP",
                is_active=True,
                is_nifty_200=True,
            )
        ]
    )
    feed.seed_daily_stats(
        key,
        DailyStockStats(
            symbol="TESTVWAP",
            upstox_key=key,
            ltp=520.5,
            prev_close=498.0,
            pdh=519.0,
            pdl=495.0,
            avg_daily_volume_20=10_000_000,
            adr_pct=3.2,
            adr_points=16.0,
            atr_14=15.0,
            sma_50=480.0,
            sma_200=450.0,
            above_50_dma=True,
            above_200_dma=True,
            circuit_band_pct=20.0,
        ),
    )

    session_start = datetime(2026, 12, 1, 9, 15, tzinfo=IST)
    bars: list[Candle] = []
    for idx in range(260):
        ts = session_start + timedelta(minutes=idx)
        if idx < 60:
            bars.append(
                Candle(
                    timestamp=ts,
                    open=500.0,
                    high=500.5,
                    low=499.5,
                    close=500.0,
                    volume=500_000,
                )
            )
        elif idx < 259:
            bars.append(
                Candle(
                    timestamp=ts,
                    open=520.0,
                    high=520.5,
                    low=519.5,
                    close=520.0,
                    volume=5_000,
                )
            )
        else:
            # 13:34 IST bar: PDH Breakout-Retest trigger above pdh=519.0
            bars.append(
                Candle(
                    timestamp=ts,
                    open=519.2,
                    high=521.0,
                    low=518.8,
                    close=520.5,
                    volume=20_000,
                )
            )

    for bar in bars:
        await feed.inject_closed_candle(key, bar)

    retained_1m = feed.get_candles(key, "1m", 400)
    assert len(retained_1m) == 260

    bars_15m = feed.get_candles(key, "15m", 30)
    assert len(bars_15m) == 18
    assert (bars_15m[1].timestamp - bars_15m[0].timestamp) == timedelta(minutes=15)
    assert (bars_15m[2].timestamp - bars_15m[1].timestamp) == timedelta(minutes=15)
    assert bars_15m[0].volume == 15 * 500_000

    trigger = await scanner.on_candle_closed(key, bars[-1])
    assert trigger is not None
    assert trigger.strategy_name == "PDH Breakout-Retest"
    assert 500.0 <= trigger.vwap <= 501.5


# ---------------------------------------------------------------------------
# Scenario 3: 09:12 Pre-Open Re-rank & 09:25 Gap-and-Go Warmup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_0912_pre_open_rerank_and_0925_gap_and_go_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 09:12 pre-open re-ranking and prior-day 1m warmup enabling 09:27 Gap-and-Go."""
    sb = _MockSupabase()
    sb.table("watchlist").insert(
        [
            {
                "symbol": "OLDLEAD",
                "isin": "INE001A01001",
                "upstox_key": "NSE_EQ|INE001A01001",
                "groww_symbol": "NSE-OLDLEAD",
                "is_active": True,
                "is_nifty_200": True,
            },
            {
                "symbol": "GAPLEAD",
                "isin": "INE002A01002",
                "upstox_key": "NSE_EQ|INE002A01002",
                "groww_symbol": "NSE-GAPLEAD",
                "is_active": True,
                "is_nifty_200": True,
            },
        ]
    ).execute()

    settings = _make_settings(screener_enabled=True, screener_max_active_keys=80)
    feed = UpstoxFeedManager(settings)
    groww = GrowwExecutor(settings, supabase_client=sb)
    scheduler = MarketScheduler(settings, feed, groww, supabase_client=sb)

    # Simulate 08:45 screen having only OLDLEAD
    scheduler._screened_symbol_map = {"NSE_EQ|INE001A01001": "OLDLEAD"}

    monkeypatch.setattr(
        "app.scheduler.now_ist",
        lambda: datetime(2026, 12, 1, 9, 12, tzinfo=IST),
    )
    monkeypatch.setattr(
        feed,
        "screen_stocks_in_play",
        AsyncMock(
            return_value=[
                {
                    "upstox_key": "NSE_EQ|INE002A01002",
                    "symbol": "GAPLEAD",
                    "score": 96.0,
                },
                {
                    "upstox_key": "NSE_EQ|INE001A01001",
                    "symbol": "OLDLEAD",
                    "score": 45.0,
                },
            ]
        ),
    )
    monkeypatch.setattr(feed, "refresh_daily_stats", AsyncMock(return_value={}))
    monkeypatch.setattr(
        feed,
        "fetch_preopen_gaps",
        AsyncMock(return_value={"NSE_EQ|INE002A01002": {"gap_pct": 3.4}}),
    )

    await scheduler.pre_open_scan()
    assert "NSE_EQ|INE002A01002" in scheduler._screened_symbol_map
    assert list(scheduler._screened_symbol_map.keys())[0] == "NSE_EQ|INE002A01002"

    # Part B: Prior-session 1m warmup + immediate Gap-and-Go at 09:27 IST
    now_0927 = datetime(2026, 12, 1, 9, 27, tzinfo=IST)
    monkeypatch.setattr("app.broker.upstox_feed.now_ist", lambda: now_0927)

    warm_feed = UpstoxFeedManager(_make_settings(upstox_analytics_token="dummy"))
    _seed_bullish_nifty(warm_feed, vix=14.0)
    gap_key = "NSE_EQ|INE002A01002"
    warm_scanner = QuantScanner(_make_settings(), warm_feed)
    warm_scanner.seed_watchlist(
        [
            WatchlistItem(
                id="wl-gap",
                symbol="GAPLEAD",
                isin="INE002A01002",
                upstox_key=gap_key,
                groww_symbol="NSE-GAPLEAD",
                is_active=True,
                is_nifty_200=True,
            )
        ]
    )
    warm_feed.seed_daily_stats(
        gap_key,
        DailyStockStats(
            symbol="GAPLEAD",
            upstox_key=gap_key,
            ltp=518.0,
            prev_close=500.0,
            avg_daily_volume_20=1_000_000,
            adr_pct=3.5,
            adr_points=17.5,
            atr_14=16.0,
            sma_50=480.0,
            sma_200=450.0,
            above_50_dma=True,
            above_200_dma=True,
            circuit_band_pct=20.0,
        ),
    )

    prior_base = datetime(2026, 11, 30, 15, 0, tzinfo=IST)
    prior_25 = [
        Candle(
            timestamp=prior_base + timedelta(minutes=i),
            open=499.5,
            high=501.0,
            low=499.0,
            close=500.0,
            volume=10_000,
        )
        for i in range(25)
    ]
    monkeypatch.setattr(
        warm_feed, "fetch_historical_candles", AsyncMock(return_value=prior_25)
    )

    warmed_count = await warm_feed.warm_prior_session_1m_candles([gap_key], count=25)
    assert warmed_count == 1
    assert len(warm_feed.get_candles(gap_key, "1m", 50)) == 25

    bar_0925 = Candle(
        timestamp=datetime(2026, 12, 1, 9, 25, tzinfo=IST),
        open=516.0,
        high=518.0,
        low=515.5,
        close=517.0,
        volume=30_000,
    )
    bar_0926 = Candle(
        timestamp=datetime(2026, 12, 1, 9, 26, tzinfo=IST),
        open=517.0,
        high=518.5,
        low=516.5,
        close=518.0,
        volume=30_000,
    )
    bar_0927 = Candle(
        timestamp=now_0927,
        open=518.0,
        high=522.0,
        low=517.8,
        close=521.5,
        volume=50_000,
    )
    await warm_feed.inject_closed_candle(gap_key, bar_0925)
    await warm_feed.inject_closed_candle(gap_key, bar_0926)

    trigger = await warm_scanner.on_candle_closed(gap_key, bar_0927)
    assert trigger is not None
    assert trigger.strategy_name == "Gap-and-Go"
    assert trigger.side_bias == "BUY"
    assert trigger.trade_type == "INTRADAY"
    assert trigger.vwap > 515.0


# ---------------------------------------------------------------------------
# Scenario 4: VWAP Pullback Volume Noise & Counter-Trend Filter
# ---------------------------------------------------------------------------


def test_vwap_pullback_noise_and_counter_trend_filter() -> None:
    """Verify VWAP Pullback rejects 0.42x noise & weak counter-trend SELL, allows 1.2x BUY."""
    session_d = date(2026, 12, 1)
    base_5m = datetime(2026, 12, 1, 10, 0, tzinfo=IST)
    candles_5m_buy = [
        Candle(
            timestamp=base_5m + timedelta(minutes=5 * i),
            open=500.5,
            high=502.0,
            low=499.8,
            close=501.5,
            volume=50_000,
        )
        for i in range(6)
    ]

    # 1. Dead 0.42x volume is rejected
    dead_vol_ctx = StrategyContext(
        symbol="TEST",
        now_t=time(10, 30),
        session_date=session_d,
        candles_1m=[],
        candles_5m=candles_5m_buy,
        candles_15m=[],
        daily_candles=[],
        close_price=502.5,
        open_price=500.5,
        high_price=503.0,
        low_price=500.2,
        latest_volume=4_200,
        prior_volume=10_000,
        volume_ma_20=10_000.0,
        volume_ratio=0.42,
        vwap=500.0,
        ema_9=502.0,
        ema_21=500.0,
        ema_9_5m=503.0,
        ema_21_5m=500.5,
        rsi_14=60.0,
        nifty_above_20_ema=True,
        nifty_above_50_ema=True,
    )
    assert evaluate_intraday_orb_vwap(dead_vol_ctx) is None

    # 2. Weak counter-trend SELL against bullish Nifty (above 20 & 50 EMA) is rejected
    candles_5m_sell = [
        Candle(
            timestamp=base_5m + timedelta(minutes=5 * i),
            open=499.5,
            high=500.2,
            low=498.0,
            close=498.5,
            volume=50_000,
        )
        for i in range(6)
    ]
    weak_ct_sell = StrategyContext(
        symbol="TEST",
        now_t=time(10, 30),
        session_date=session_d,
        candles_1m=[],
        candles_5m=candles_5m_sell,
        candles_15m=[],
        daily_candles=[],
        close_price=497.5,
        open_price=499.5,
        high_price=499.8,
        low_price=497.2,
        latest_volume=10_000,
        prior_volume=10_000,
        volume_ma_20=10_000.0,
        volume_ratio=1.0,
        vwap=500.0,
        ema_9=498.0,
        ema_21=500.5,
        ema_9_5m=497.5,
        ema_21_5m=500.5,
        rsi_14=42.0,
        rvol=1.4,
        gap_pct=0.0,
        nifty_above_20_ema=True,
        nifty_above_50_ema=True,
    )
    assert evaluate_intraday_orb_vwap(weak_ct_sell) is None

    # 3. Strong 1.2x aligned BUY pullback (ema_9_5m > ema_21_5m) succeeds
    aligned_buy_ctx = StrategyContext(
        symbol="TEST",
        now_t=time(10, 30),
        session_date=session_d,
        candles_1m=[],
        candles_5m=candles_5m_buy,
        candles_15m=[],
        daily_candles=[],
        close_price=502.5,
        open_price=500.5,
        high_price=503.0,
        low_price=500.2,
        latest_volume=12_000,
        prior_volume=10_000,
        volume_ma_20=10_000.0,
        volume_ratio=1.2,
        vwap=500.0,
        ema_9=502.0,
        ema_21=500.0,
        ema_9_5m=503.0,
        ema_21_5m=500.5,
        rsi_14=60.0,
        nifty_above_20_ema=True,
        nifty_above_50_ema=True,
    )
    sig = evaluate_intraday_orb_vwap(aligned_buy_ctx)
    assert sig is not None
    assert sig.strategy_name == "Institutional VWAP Pullback"
    assert sig.side_bias == "BUY"


# ---------------------------------------------------------------------------
# Scenario 5: VCP, ORB RSI, 2-Bar PDH Sweep, Virgin CPR & Darvas Stop Cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vcp_orb_2bar_pdh_sweep_virgin_cpr_and_darvas() -> None:
    """Verify VCP range_1m=16, ORB RSI=77.5, 2-bar PDH sweep, Virgin CPR tracking, and Darvas stop cap."""
    session_d = date(2026, 12, 1)
    base_ts = datetime(2026, 12, 1, 9, 30, tzinfo=IST)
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

    # 1. swing_vcp_sepa: adr_pct=3.5, range_1m_pct=16.0, stop >= 2% away
    vcp_ctx = StrategyContext(
        symbol="VCP",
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
        adr_pct=3.5,
        adr_points=17.5,
        range_1m_pct=16.0,
    )
    vcp_sig = evaluate_swing_vcp_sepa(vcp_ctx)
    assert vcp_sig is not None
    assert vcp_sig.strategy_name == "VCP SEPA"
    assert vcp_sig.suggested_stop is not None
    assert (vcp_ctx.close_price - vcp_sig.suggested_stop) / vcp_ctx.close_price >= 0.02

    # 2. ORB passes rsi_14=77.5
    orb_ctx = StrategyContext(
        symbol="ORBTEST",
        now_t=time(9, 45),
        session_date=session_d,
        candles_1m=bars_1m,
        candles_5m=[],
        candles_15m=[],
        daily_candles=[],
        close_price=510.0,
        open_price=506.0,
        high_price=511.0,
        low_price=505.5,
        latest_volume=36_000,
        prior_volume=15_000,
        volume_ma_20=20_000.0,
        volume_ratio=1.8,
        rvol=2.3,
        vwap=504.0,
        ema_9=507.0,
        ema_21=503.0,
        rsi_14=77.5,
        orh=508.0,
        orl=501.0,
    )
    orb_sig = evaluate_intraday_orb_vwap(orb_ctx)
    assert orb_sig is not None
    assert orb_sig.strategy_name == "ORB"
    assert orb_sig.side_bias == "BUY"

    # 3a. intraday_cpr_pdh catches 2-bar PDH liquidity sweep (bar[-2] pierced PDH, bar[-1] closed below)
    sweep_bars = [
        Candle(
            timestamp=base_ts + timedelta(minutes=i),
            open=508.0,
            high=509.0,
            low=507.0,
            close=508.5,
            volume=15_000,
        )
        for i in range(4)
    ] + [
        Candle(
            timestamp=base_ts + timedelta(minutes=4),
            open=509.5,
            high=512.0,  # pierced PDH=510.0 on prior bar
            low=509.0,
            close=510.2,
            volume=25_000,
        ),
        Candle(
            timestamp=base_ts + timedelta(minutes=5),
            open=509.2,
            high=509.5,  # current bar did not re-pierce PDH
            low=507.0,
            close=507.5,  # reclaimed inside PDH
            volume=22_000,
        ),
    ]
    sweep_ctx = StrategyContext(
        symbol="SWEEP",
        now_t=time(10, 15),
        session_date=session_d,
        candles_1m=sweep_bars,
        candles_5m=[],
        candles_15m=[],
        daily_candles=[],
        close_price=507.5,
        open_price=509.2,
        high_price=509.5,
        low_price=507.0,
        latest_volume=22_000,
        prior_volume=25_000,
        volume_ma_20=18_000.0,
        volume_ratio=1.22,
        vwap=504.0,
        ema_9=508.0,
        ema_21=506.0,
        rsi_14=52.0,
        pdh=510.0,
        pdl=495.0,
        cpr_pivot=503.0,
    )
    sweep_sig = evaluate_intraday_cpr_pdh(sweep_ctx)
    assert sweep_sig is not None
    assert sweep_sig.strategy_name == "PDH Liquidity-Sweep Reversal"
    assert sweep_sig.side_bias == "SELL"
    assert sweep_sig.suggested_stop == 512.0

    # 3b. Virgin CPR consumed tracking (strategy-level + QuantScanner session tracking)
    virgin_band = (495.0, 496.0)
    vcpr_ctx = StrategyContext(
        symbol="VCPR",
        now_t=time(10, 30),
        session_date=session_d,
        candles_1m=bars_1m,
        candles_5m=[],
        candles_15m=[],
        daily_candles=[],
        close_price=497.5,
        open_price=496.2,
        high_price=498.0,
        low_price=495.8,
        latest_volume=20_000,
        prior_volume=15_000,
        volume_ma_20=15_000.0,
        volume_ratio=1.33,
        vwap=497.0,
        ema_9=496.5,
        ema_21=496.0,
        rsi_14=54.0,
        virgin_cprs=[virgin_band],
        consumed_virgin_cprs=set(),
    )
    vcpr_sig = evaluate_intraday_cpr_pdh(vcpr_ctx)
    assert vcpr_sig is not None and vcpr_sig.strategy_name == "Virgin CPR Reversal"

    vcpr_ctx.consumed_virgin_cprs = {virgin_band}
    assert evaluate_intraday_cpr_pdh(vcpr_ctx) is None

    # End-to-end QuantScanner tracking of consumed_virgin_cprs
    feed = UpstoxFeedManager(_make_settings())
    _seed_bullish_nifty(feed, vix=13.5)
    vkey = "NSE_EQ|INE888A01018"
    scanner = QuantScanner(_make_settings(cooldown_minutes=1), feed)
    scanner.seed_watchlist(
        [
            WatchlistItem(
                id="wl-vcpr",
                symbol="VCPR",
                isin="INE888A01018",
                upstox_key=vkey,
                groww_symbol="NSE-VCPR",
                is_active=True,
                is_nifty_200=True,
            )
        ]
    )
    feed.seed_daily_stats(
        vkey,
        DailyStockStats(
            symbol="VCPR",
            upstox_key=vkey,
            ltp=497.5,
            prev_close=497.0,
            avg_daily_volume_20=500_000,
            adr_pct=2.2,
            adr_points=11.0,
            atr_14=10.0,
            sma_50=480.0,
            sma_200=460.0,
            above_50_dma=True,
            above_200_dma=True,
            circuit_band_pct=20.0,
            virgin_cprs=[virgin_band],
        ),
    )
    t_start = datetime(2026, 12, 1, 9, 45, tzinfo=IST)
    for i in range(21):
        await feed.inject_closed_candle(
            vkey,
            Candle(
                timestamp=t_start + timedelta(minutes=i),
                open=497.5,
                high=498.0,
                low=497.0,
                close=497.5,
                volume=20_000,
            ),
        )
    vcpr_bar1 = Candle(
        timestamp=t_start + timedelta(minutes=21),
        open=496.2,
        high=498.0,
        low=495.8,
        close=497.5,
        volume=30_000,
    )
    trig1 = await scanner.on_candle_closed(vkey, vcpr_bar1)
    assert trig1 is not None and trig1.strategy_name == "Virgin CPR Reversal"
    assert virgin_band in scanner._consumed_virgin_cprs[(session_d, vkey)]

    # After 2m (> cooldown_minutes=1), the same Virgin CPR band stays consumed
    vcpr_bar2 = Candle(
        timestamp=t_start + timedelta(minutes=23),
        open=496.2,
        high=498.0,
        low=495.8,
        close=497.5,
        volume=30_000,
    )
    assert await scanner.on_candle_closed(vkey, vcpr_bar2) is None

    # 4. swing_darvas caps stop within 0.9 * adr_points
    d_base = datetime(2026, 11, 20, 9, 15, tzinfo=IST)
    daily_bars = [
        Candle(
            timestamp=d_base + timedelta(days=i),
            open=490.0,
            high=510.0,
            low=460.0,  # wide box floor 55 pts below breakout
            close=500.0,
            volume=100_000,
        )
        for i in range(4)
    ]
    darvas_ctx = StrategyContext(
        symbol="DARVAS",
        now_t=time(15, 10),
        session_date=session_d,
        candles_1m=bars_1m,
        candles_5m=[],
        candles_15m=[],
        daily_candles=daily_bars,
        close_price=515.0,
        open_price=508.0,
        high_price=516.0,
        low_price=507.0,
        latest_volume=30_000,
        prior_volume=10_000,
        volume_ma_20=15_000.0,
        volume_ratio=2.0,
        vwap=510.0,
        ema_9=511.0,
        ema_21=506.0,
        rsi_14=66.0,
        high_52w=520.0,
        adr_points=15.0,
    )
    darvas_sig = evaluate_swing_darvas(darvas_ctx)
    assert darvas_sig is not None and darvas_sig.suggested_stop is not None
    assert darvas_sig.suggested_stop == round(515.0 - 0.9 * 15.0, 2)
    assert (darvas_ctx.close_price - darvas_sig.suggested_stop) <= (0.9 * 15.0 + 1e-6)


# ---------------------------------------------------------------------------
# Scenario 6: Gate 3 News Skip, 45m Cooldown, RSS Freshness, Recovery & Unfreeze
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gate3_sequential_news_skip_45m_cooldown_rss_freshness_recovery_and_unfreeze(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify sequential AI short-circuit, 45m cooldown, 7d RSS filter, recovery & corp-action unfreeze."""
    sb = _MockSupabase()
    settings = _make_settings()

    # Keep TestClient startup outside 09:15-15:30 so recovery task does not trigger on lifespan start
    monkeypatch.setattr(
        "app.scheduler.now_ist",
        lambda: datetime(2026, 12, 1, 8, 30, tzinfo=IST),
    )
    app = create_app(settings=settings, supabase_client=sb)

    key = "NSE_EQ|INE002A01018"
    extend_calls: list[tuple[str, int]] = []

    with TestClient(app):
        feed: UpstoxFeedManager = app.state.upstox_feed
        scanner: QuantScanner = app.state.scanner
        pipeline: MultiAgentPipeline = app.state.pipeline

        _seed_bullish_nifty(feed, vix=13.5)
        scanner.seed_watchlist(
            [
                WatchlistItem(
                    id="wl-rel",
                    symbol="RELIANCE",
                    isin="INE002A01018",
                    upstox_key=key,
                    groww_symbol="NSE-RELIANCE",
                    is_active=True,
                    is_nifty_200=True,
                )
            ]
        )
        feed.seed_daily_stats(
            key,
            DailyStockStats(
                symbol="RELIANCE",
                upstox_key=key,
                ltp=510.0,
                prev_close=500.0,
                pdh=508.0,
                pdl=496.0,
                avg_daily_volume_20=1_000_000,
                adr_pct=2.5,
                adr_points=12.5,
                atr_14=12.0,
                sma_50=480.0,
                sma_200=450.0,
                above_50_dma=True,
                above_200_dma=True,
                circuit_band_pct=20.0,
            ),
        )

        # Pre-seed 21 1m bars prior to 10:00 IST so callback only evaluates the 10:00 breakout bar
        t_base = datetime(2026, 12, 1, 9, 39, tzinfo=IST)
        for i in range(21):
            await feed.inject_closed_candle(
                key,
                Candle(
                    timestamp=t_base + timedelta(minutes=i),
                    open=504.0,
                    high=505.0,
                    low=503.0,
                    close=504.5,
                    volume=10_000,
                ),
            )

        current_clock = datetime(2026, 12, 1, 10, 0, tzinfo=IST)
        monkeypatch.setattr("app.engine.quant_scanner.now_ist", lambda: current_clock)
        monkeypatch.setattr("app.engine.agents.now_ist", lambda: current_clock)

        tech_reject = TechnicalPrediction(
            approved=False,
            side="BUY",
            strategy_name="PDH Breakout-Retest",
            confidence=0.3,
            entry_price=510.0,
            stop_loss=504.0,
            target_price=525.0,
            nifty_trend="BULLISH",
            setup_quality="WEAK",
            summary="Rejected by Technical AI",
        )
        monkeypatch.setattr(
            pipeline, "_run_technical_agent", AsyncMock(return_value=tech_reject)
        )
        news_spy = AsyncMock()
        monkeypatch.setattr(pipeline, "_run_news_agent", news_spy)

        orig_extend = scanner.extend_cooldown

        def _spy_extend(upstox_key: str, minutes: int = 45) -> None:
            extend_calls.append((upstox_key, minutes))
            orig_extend(upstox_key, minutes=minutes)

        monkeypatch.setattr(scanner, "extend_cooldown", _spy_extend)

        bar_1000 = Candle(
            timestamp=current_clock,
            open=508.5,
            high=511.0,
            low=507.8,
            close=510.5,
            volume=30_000,
        )
        await feed.inject_closed_candle(key, bar_1000)

        assert news_spy.await_count == 0
        counts = pipeline.get_daily_gate_counts()
        assert counts["triggers_evaluated"] == 1
        assert counts["technical_rejected"] == 1
        assert counts["news_rejected"] == 0
        assert extend_calls == [(key, 45)]

        # 20 minutes later (> 15m default cooldown, < 45m extended cooldown) must be blocked
        bar_1020 = Candle(
            timestamp=current_clock + timedelta(minutes=20),
            open=508.5,
            high=511.5,
            low=507.8,
            close=510.8,
            volume=35_000,
        )
        assert await scanner.on_candle_closed(key, bar_1020) is None
        assert scanner._is_in_cooldown(key, current_clock + timedelta(minutes=20)) is True
        assert scanner._is_in_cooldown(key, current_clock + timedelta(minutes=46)) is False

        # Part B: _fetch_stock_headlines drops 20-day-old RSS item and keeps 1-day-old item
        now_ref = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        old_pub = format_datetime(now_ref - timedelta(days=20))
        fresh_pub = format_datetime(now_ref - timedelta(days=1))
        rss_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<rss><channel>"
            f"<item><title>Stale 20d headline</title><pubDate>{old_pub}</pubDate></item>"
            f"<item><title>Fresh 1d headline</title><pubDate>{fresh_pub}</pubDate></item>"
            "</channel></rss>"
        )

        monkeypatch.setattr("app.engine.agents.now_utc", lambda: now_ref)
        orig_async_client = httpx.AsyncClient
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, text=rss_xml, request=request)
        )
        monkeypatch.setattr(
            "app.engine.agents.httpx.AsyncClient",
            lambda **kwargs: orig_async_client(transport=transport, **kwargs),
        )

        headlines = await pipeline._fetch_stock_headlines("RELIANCE")
        assert headlines == ["Fresh 1d headline"]

    # Part C: Same-day recovery preserves LOCKED_DAILY & daily_realized_pnl; corp-action auto-unfreeze
    recovery_now = datetime(2026, 12, 1, 10, 0, tzinfo=IST)
    today_date = recovery_now.date()
    monkeypatch.setattr("app.scheduler.now_ist", lambda: recovery_now)

    sb.tables["system_state"][0].update(
        {
            "trading_mode": "LOCKED_DAILY",
            "paused_reason": "2 consecutive losses",
            "daily_realized_pnl": -105.0,
            "consecutive_losses": 2,
            "last_trading_date": today_date.isoformat(),
        }
    )
    sb.tables["watchlist"] = [
        {
            "id": "wl-old-corp",
            "symbol": "OLDCORP",
            "isin": "INE003A01003",
            "upstox_key": "NSE_EQ|INE003A01003",
            "is_active": True,
            "is_nifty_200": True,
            "is_asm_gsm": False,
            "is_frozen": True,
            "freeze_reason": "CORP_ACTION_FREEZE 2026-11-23: Bonus issue",
            "updated_at": (recovery_now - timedelta(days=8))
            .astimezone(timezone.utc)
            .isoformat(),
        },
        {
            "id": "wl-new-corp",
            "symbol": "NEWCORP",
            "isin": "INE004A01004",
            "upstox_key": "NSE_EQ|INE004A01004",
            "is_active": True,
            "is_nifty_200": True,
            "is_asm_gsm": False,
            "is_frozen": True,
            "freeze_reason": "CORP_ACTION_FREEZE 2026-11-29: Stock split",
            "updated_at": (recovery_now - timedelta(days=2))
            .astimezone(timezone.utc)
            .isoformat(),
        },
    ]

    groww = GrowwExecutor(settings, supabase_client=sb)
    sched_feed = UpstoxFeedManager(settings)
    scheduler = MarketScheduler(settings, sched_feed, groww, supabase_client=sb)
    monkeypatch.setattr("app.scheduler.sync_watchlist_symbols", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "run_two_stage_screener", AsyncMock(return_value={}))

    await scheduler.pre_market_prep(is_recovery=True)

    recovered_state = await groww.get_system_state()
    assert recovered_state.trading_mode == "LOCKED_DAILY"
    assert recovered_state.daily_realized_pnl == -105.0
    assert recovered_state.consecutive_losses == 2

    rows_by_sym = {row["symbol"]: row for row in sb.tables["watchlist"]}
    assert rows_by_sym["OLDCORP"]["is_frozen"] is False
    assert rows_by_sym["OLDCORP"]["freeze_reason"] is None
    assert rows_by_sym["NEWCORP"]["is_frozen"] is True
    assert "CORP_ACTION_FREEZE" in str(rows_by_sym["NEWCORP"]["freeze_reason"])
