"""Deterministic end-to-end and API guardrail tests for the trading-agent backend."""

from __future__ import annotations

import copy
import gzip
import json
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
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
from app.broker.symbol_sync import (  # noqa: E402
    GROWW_INSTRUMENTS_URL,
    NIFTY_200_CSV_URL,
    UPSTOX_INSTRUMENTS_URL,
    seed_nifty200_watchlist,
    sync_watchlist_symbols,
)
from app.broker.upstox_feed import NIFTY_50_KEY, UpstoxFeedManager  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import IST, now_ist, now_utc, set_supabase_client  # noqa: E402
from app.engine.classifier import (  # noqa: E402
    AntiLossGuard,
    MarketSnapshot,
    RiskConfig,
    TradeClassifier,
    TradeType,
)
from app.main import create_app, process_proposal_decision  # noqa: E402
from app.models import (  # noqa: E402
    Candle,
    DailyStockStats,
    NewsSentimentResult,
    TechnicalPrediction,
)
from app.scheduler import MarketScheduler  # noqa: E402


# ---------------------------------------------------------------------------
# In-memory MockSupabaseClient
# ---------------------------------------------------------------------------


def _parse_iso_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or datetime into a timezone-aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            normalized = value.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _compare_gte(row_value: Any, target_value: Any) -> bool:
    """Compare column and filter values for `.gte()` with ISO timestamp awareness."""
    if row_value is None:
        return False
    row_dt = _parse_iso_datetime(row_value)
    target_dt = _parse_iso_datetime(target_value)
    if row_dt is not None and target_dt is not None:
        return row_dt >= target_dt
    return row_value >= target_value


@dataclass
class MockSupabaseResponse:
    """Response object mirroring supabase-py's `.data` and `.count` attributes."""

    data: list[dict[str, Any]]
    count: int | None = None


class MockQueryBuilder:
    """Fluent query builder supporting select, insert, upsert, update, eq, neq, gte, order, limit, and execute."""

    def __init__(self, store: MockSupabaseClient, table_name: str) -> None:
        self._store = store
        self._table_name = table_name
        self._operation: str = "select"
        self._columns: str = "*"
        self._count_mode: str | None = None
        self._payload: Any = None
        self._on_conflict: str | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._order_by: tuple[str, bool] | None = None
        self._limit_count: int | None = None

    def select(
        self, columns: str = "*", count: str | None = None
    ) -> MockQueryBuilder:
        self._operation = "select"
        self._columns = columns
        self._count_mode = count
        return self

    def insert(
        self, payload: dict[str, Any] | list[dict[str, Any]]
    ) -> MockQueryBuilder:
        self._operation = "insert"
        self._payload = payload
        return self

    def upsert(
        self,
        payload: dict[str, Any] | list[dict[str, Any]],
        on_conflict: str | None = None,
    ) -> MockQueryBuilder:
        self._operation = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def update(self, payload: dict[str, Any]) -> MockQueryBuilder:
        self._operation = "update"
        self._payload = payload
        return self

    def eq(self, column: str, value: Any) -> MockQueryBuilder:
        self._filters.append(("eq", column, value))
        return self

    def neq(self, column: str, value: Any) -> MockQueryBuilder:
        self._filters.append(("neq", column, value))
        return self

    def gte(self, column: str, value: Any) -> MockQueryBuilder:
        self._filters.append(("gte", column, value))
        return self

    def order(self, column: str, desc: bool = False) -> MockQueryBuilder:
        self._order_by = (column, desc)
        return self

    def limit(self, count: int) -> MockQueryBuilder:
        self._limit_count = count
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        for op, col, expected in self._filters:
            actual = row.get(col)
            if op == "eq" and actual != expected:
                return False
            if op == "neq" and actual == expected:
                return False
            if op == "gte" and not _compare_gte(actual, expected):
                return False
        return True

    def _project_row(self, row: dict[str, Any]) -> dict[str, Any]:
        if self._columns.strip() == "*":
            return copy.deepcopy(row)
        cols = [c.strip() for c in self._columns.split(",") if c.strip()]
        return {col: copy.deepcopy(row.get(col)) for col in cols}

    def execute(self) -> MockSupabaseResponse:
        return self._store._execute_query(self)


class MockSupabaseClient:
    """Thread-safe in-memory Supabase client supporting atomic conditional updates."""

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

    def table(self, name: str) -> MockQueryBuilder:
        with self._lock:
            self.tables.setdefault(name, [])
        return MockQueryBuilder(self, name)

    def _prepare_insert_row(
        self, table_name: str, raw_row: dict[str, Any]
    ) -> dict[str, Any]:
        row = copy.deepcopy(raw_row)
        now_iso = datetime.now(timezone.utc).isoformat()
        if not row.get("id"):
            row["id"] = str(uuid4())

        if table_name == "watchlist":
            row.setdefault("exchange", "NSE")
            row.setdefault("is_active", True)
            row.setdefault("is_nifty_200", True)
            row.setdefault("is_asm_gsm", False)
            row.setdefault("is_frozen", False)
            row.setdefault("created_at", now_iso)
            row.setdefault("updated_at", now_iso)
        elif table_name == "trade_proposals":
            row.setdefault("status", "PENDING_APPROVAL")
            row.setdefault("agent_reasoning", {})
            row.setdefault("created_at", now_iso)
        elif table_name == "executed_trades":
            row.setdefault("is_paper_trade", True)
            row.setdefault("status", "OPEN")
            row.setdefault("pnl", 0.0)
            row.setdefault("breakeven_locked", False)
            row.setdefault("metadata", {})
            row.setdefault("executed_at", now_iso)
        elif table_name == "system_state":
            row.setdefault("updated_at", now_iso)
        else:
            row.setdefault("created_at", now_iso)

        return row

    def _execute_query(self, query: MockQueryBuilder) -> MockSupabaseResponse:
        with self._lock:
            rows = self.tables.setdefault(query._table_name, [])

            if query._operation == "insert":
                items = (
                    query._payload
                    if isinstance(query._payload, list)
                    else [query._payload]
                )
                inserted: list[dict[str, Any]] = []
                for item in items:
                    prepared = self._prepare_insert_row(query._table_name, item)
                    rows.append(prepared)
                    inserted.append(copy.deepcopy(prepared))
                return MockSupabaseResponse(data=inserted)

            if query._operation == "upsert":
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
                now_iso = datetime.now(timezone.utc).isoformat()
                upserted: list[dict[str, Any]] = []
                for item in items:
                    existing = None
                    if conflict_cols and all(
                        item.get(col) is not None for col in conflict_cols
                    ):
                        for row in rows:
                            if all(row.get(col) == item.get(col) for col in conflict_cols):
                                existing = row
                                break
                    if existing is not None:
                        existing.update(copy.deepcopy(item))
                        if not existing.get("id"):
                            existing["id"] = str(uuid4())
                        existing.setdefault("created_at", now_iso)
                        if (
                            query._table_name in ("watchlist", "system_state")
                            or "updated_at" in existing
                        ):
                            existing["updated_at"] = now_iso
                        upserted.append(copy.deepcopy(existing))
                    else:
                        prepared = self._prepare_insert_row(query._table_name, item)
                        rows.append(prepared)
                        upserted.append(copy.deepcopy(prepared))
                return MockSupabaseResponse(data=upserted)

            if query._operation == "update":
                updated: list[dict[str, Any]] = []
                now_iso = datetime.now(timezone.utc).isoformat()
                for row in rows:
                    if query._matches(row):
                        row.update(copy.deepcopy(query._payload))
                        if query._table_name in ("watchlist", "system_state"):
                            row["updated_at"] = now_iso
                        updated.append(copy.deepcopy(row))
                return MockSupabaseResponse(data=updated)

            matched = [row for row in rows if query._matches(row)]
            count = len(matched) if query._count_mode == "exact" else None

            if query._order_by is not None:
                order_col, desc = query._order_by
                non_null = [r for r in matched if r.get(order_col) is not None]
                nulls = [r for r in matched if r.get(order_col) is None]
                non_null.sort(key=lambda r: r[order_col], reverse=desc)
                matched = non_null + nulls

            if query._limit_count is not None:
                matched = matched[: max(0, query._limit_count)]

            projected = [query._project_row(row) for row in matched]
            return MockSupabaseResponse(data=projected, count=count)


# ---------------------------------------------------------------------------
# Fake Telegram PTB objects
# ---------------------------------------------------------------------------


class FakePTBUpdater:
    """Minimal async updater stub for python-telegram-bot Application."""

    def __init__(self) -> None:
        self.running = False

    async def start_polling(self, drop_pending_updates: bool = True) -> None:
        self.running = True

    async def stop(self) -> None:
        self.running = False


class FakePTBBot:
    """Captures outgoing Telegram bot messages without network calls."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.sent_messages.append(kwargs)
        return SimpleNamespace(message_id=len(self.sent_messages))


class FakePTBApplication:
    """In-memory replacement for `telegram.ext.Application`."""

    def __init__(self) -> None:
        self.bot = FakePTBBot()
        self.updater = FakePTBUpdater()
        self.handlers: list[Any] = []
        self.running = False

    def add_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    async def initialize(self) -> None:
        return None

    async def start(self) -> None:
        self.running = True

    async def stop(self) -> None:
        self.running = False

    async def shutdown(self) -> None:
        return None


class FakePTBApplicationBuilder:
    """Fluent builder returning a shared `FakePTBApplication` instance."""

    def __init__(self, app_factory: Callable[[], FakePTBApplication]) -> None:
        self._app_factory = app_factory

    def token(self, _token: str) -> FakePTBApplicationBuilder:
        return self

    def build(self) -> FakePTBApplication:
        return self._app_factory()


# ---------------------------------------------------------------------------
# Shared test helpers & fixtures
# ---------------------------------------------------------------------------


def _make_settings(**overrides: Any) -> Settings:
    """Create deterministic test Settings isolated from external credentials."""
    defaults: dict[str, Any] = {
        "paper_trading": True,
        "api_bearer_token": "test-secret",
        "telegram_bot_token": "123:abc",
        "telegram_allowed_user_id": 999001,
        "max_slippage_pct": 0.5,
        "cooldown_minutes": 15,
        "proposal_ttl_seconds": 60,
        "upstox_analytics_token": "",
        "groww_api_key": "",
        "groww_totp_secret": "",
        "gemini_api_key": "",
        "supabase_url": "",
        "supabase_service_key": "",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _seed_reliance_watchlist(sb: MockSupabaseClient) -> dict[str, Any]:
    """Insert an active Nifty 200 RELIANCE row into MockSupabase `watchlist`."""
    res = (
        sb.table("watchlist")
        .insert(
            {
                "symbol": "RELIANCE",
                "company_name": "Reliance Industries Ltd",
                "isin": "INE002A01018",
                "upstox_key": "NSE_EQ|INE002A01018",
                "groww_symbol": "NSE-RELIANCE",
                "exchange": "NSE",
                "is_active": True,
                "is_nifty_200": True,
                "is_asm_gsm": False,
                "is_frozen": False,
            }
        )
        .execute()
    )
    return res.data[0]


def _seed_pending_proposal(
    sb: MockSupabaseClient,
    *,
    entry_price: float = 504.0,
    stop_loss: float = 496.0,
    target_price: float = 530.0,
    expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Insert a `PENDING_APPROVAL` trade proposal into MockSupabase."""
    exp = expires_at or (now_utc() + timedelta(seconds=60))
    res = (
        sb.table("trade_proposals")
        .insert(
            {
                "symbol": "RELIANCE",
                "isin": "INE002A01018",
                "upstox_key": "NSE_EQ|INE002A01018",
                "groww_symbol": "NSE-RELIANCE",
                "side": "BUY",
                "trade_type": "INTRADAY",
                "product_type": "MIS",
                "strategy_name": "ORB",
                "quantity": 7,
                "entry_price": entry_price,
                "stop_loss": stop_loss,
                "target_price": target_price,
                "risk_reward": 3.25,
                "estimated_fees": 13.20,
                "net_risk_reward": 2.44,
                "adr_points": 12.5,
                "status": "PENDING_APPROVAL",
                "agent_reasoning": {
                    "scanner": {"symbol": "RELIANCE", "strategy_name": "ORB"},
                    "technical": {"summary": "Clean ORB breakout", "strategy_name": "ORB"},
                    "news": {"summary": "Neutral"},
                    "risk": {"approved": True, "quantity": 7, "net_risk_reward": 2.44},
                },
                "expires_at": exp.isoformat(),
            }
        )
        .execute()
    )
    return res.data[0]


def _seed_rulebook_market_context(upstox_feed: UpstoxFeedManager) -> None:
    """Seed Nifty 50 bullish regime and RELIANCE ₹500 DailyStockStats."""
    upstox_feed.seed_daily_stats(
        "NSE_EQ|INE002A01018",
        DailyStockStats(
            symbol="RELIANCE",
            upstox_key="NSE_EQ|INE002A01018",
            ltp=500.0,
            prev_close=498.0,
            adr_pct=2.5,
            adr_points=12.5,
            atr_14=11.0,
            avg_daily_volume_20=1_200_000,
            sma_50=480.0,
            sma_200=460.0,
            above_50_dma=True,
            above_200_dma=True,
        ),
    )

    nifty_base = datetime(2026, 9, 15, 9, 15, 0, tzinfo=IST)
    nifty_candles = [
        Candle(
            timestamp=nifty_base + timedelta(days=idx),
            open=24000.0 + idx * 10.0,
            high=24050.0 + idx * 10.0,
            low=23980.0 + idx * 10.0,
            close=24030.0 + idx * 10.0,
            volume=0,
        )
        for idx in range(55)
    ]
    upstox_feed._daily_candles[NIFTY_50_KEY] = nifty_candles
    upstox_feed.seed_daily_stats(
        NIFTY_50_KEY,
        DailyStockStats(
            symbol="NIFTY50",
            upstox_key=NIFTY_50_KEY,
            ltp=24570.0,
            prev_close=24560.0,
            ema_20=24450.0,
            sma_50=24300.0,
        ),
    )


def _build_breakout_sequence() -> list[Candle]:
    """Build 24 baseline 1m candles (09:11-09:34 IST, ORH=502.0, ORL=496.0) + 09:35 ORB bar."""
    base_ts = datetime(2026, 11, 30, 9, 11, 0, tzinfo=IST)
    candles: list[Candle] = []

    price = 498.0
    for idx in range(24):
        open_p = round(price, 2)
        price += 0.4 if idx % 2 == 0 else -0.45
        close_p = round(price, 2)
        high_p = round(max(open_p, close_p) + 0.3, 2)
        low_p = round(min(open_p, close_p) - 0.3, 2)
        if idx == 4:  # 09:15 IST defines ORL=496.0
            low_p = 496.0
        if idx == 10:  # 09:21 IST defines ORH=502.0
            high_p = 502.0
        candles.append(
            Candle(
                timestamp=base_ts + timedelta(minutes=idx),
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=10_000,
            )
        )

    # Bar 25 (09:35 IST weekday): strong ORB breakout above ORH=502.0 and VWAP on 4.17x MA20 volume.
    candles.append(
        Candle(
            timestamp=datetime(2026, 11, 30, 9, 35, 0, tzinfo=IST),
            open=500.5,
            high=504.5,
            low=500.2,
            close=504.0,
            volume=50_000,
        )
    )
    return candles


def _make_telegram_command_update(*, user_id: int) -> tuple[SimpleNamespace, SimpleNamespace]:
    """Construct a lightweight Telegram `Update` and mock message for command handlers."""
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_message=message,
    )
    return update, message


def _make_mock_gemini_client(
    tech_prediction: TechnicalPrediction,
    news_result: NewsSentimentResult,
) -> tuple[SimpleNamespace, AsyncMock]:
    """Create a mock `google.genai` client dispatching structured outputs by schema."""

    async def _generate_content(
        *, model: str, contents: Any, config: Any
    ) -> SimpleNamespace:
        schema = (
            config.get("response_schema")
            if isinstance(config, dict)
            else getattr(config, "response_schema", None)
        )
        if schema is TechnicalPrediction or getattr(schema, "__name__", "") == "TechnicalPrediction":
            return SimpleNamespace(parsed=tech_prediction)
        if schema is NewsSentimentResult or getattr(schema, "__name__", "") == "NewsSentimentResult":
            return SimpleNamespace(parsed=news_result)
        raise AssertionError(f"Unexpected Gemini schema requested: {schema}")

    generate_mock = AsyncMock(side_effect=_generate_content)
    client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=generate_mock)
        )
    )
    return client, generate_mock


def _make_telegram_callback_update(
    *,
    user_id: int,
    data: str,
    message_html: str = "<b>Proposal Card</b>",
) -> tuple[SimpleNamespace, SimpleNamespace]:
    """Construct a lightweight Telegram `Update` and its mock `CallbackQuery`."""
    query = SimpleNamespace(
        data=data,
        message=SimpleNamespace(text_html=message_html, text=message_html),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        callback_query=query,
    )
    return update, query


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch: pytest.MonkeyPatch):
    """Reset global Supabase cache and disable background recovery network calls."""
    monkeypatch.setattr(
        MarketScheduler, "_recover_active_session", AsyncMock(return_value=None)
    )
    yield
    set_supabase_client(None)


@pytest.fixture
def fake_ptb_app(monkeypatch: pytest.MonkeyPatch) -> FakePTBApplication:
    """Patch `telegram.ext.Application` so TelegramNotifier runs fully offline."""
    ptb_app = FakePTBApplication()

    class _FakeApplication:
        @classmethod
        def builder(cls) -> FakePTBApplicationBuilder:
            return FakePTBApplicationBuilder(lambda: ptb_app)

    monkeypatch.setattr("app.notify.telegram_bot.Application", _FakeApplication)
    return ptb_app


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------


def test_classifier_windows_and_gap_and_go() -> None:
    """Gate 1 classifier enforces IST windows, Gap-and-Go exception, Swing priority, and universe."""
    classifier = TradeClassifier(RiskConfig())

    def _snap(**overrides: Any) -> MarketSnapshot:
        base = {
            "symbol": "SBIN",
            "ltp": 500.0,
            "adr_pct": 2.5,
            "avg_daily_volume": 1_000_000,
            "rvol": 2.5,
            "above_50_dma": True,
            "above_200_dma": True,
            "nifty_above_20_ema": True,
            "nifty_above_50_ema": True,
            "days_to_earnings": 10,
            "is_gap_and_go_candidate": False,
            "gap_pct": 0.0,
        }
        base.update(overrides)
        return MarketSnapshot(**base)

    # 09:20 IST always blocked even for Gap-and-Go
    res_0920 = classifier.classify(
        _snap(gap_pct=3.5, is_gap_and_go_candidate=True),
        current_time=time(9, 20),
    )
    assert res_0920.trade_type == TradeType.IGNORE

    # 09:27 IST: IGNORE for normal stock, INTRADAY for Gap-and-Go (2%-5% gap)
    assert classifier.classify(_snap(), current_time=time(9, 27)).trade_type == TradeType.IGNORE
    res_gap_0927 = classifier.classify(
        _snap(gap_pct=3.5, is_gap_and_go_candidate=True),
        current_time=time(9, 27),
    )
    assert res_gap_0927.trade_type == TradeType.INTRADAY
    assert res_gap_0927.max_qty == 7

    # 09:40 IST: prioritizes SWING when bullish macro/stock & ADR >= 3% & earnings > 3d
    res_swing = classifier.classify(
        _snap(adr_pct=3.5, days_to_earnings=10),
        current_time=time(9, 40),
    )
    assert res_swing.trade_type == TradeType.SWING
    assert res_swing.max_qty == 3

    # Falls back to INTRADAY if earnings within 3 days or Nifty < 20 EMA
    res_earnings_fallback = classifier.classify(
        _snap(adr_pct=3.5, days_to_earnings=2),
        current_time=time(9, 40),
    )
    assert res_earnings_fallback.trade_type == TradeType.INTRADAY

    res_regime_fallback = classifier.classify(
        _snap(adr_pct=3.5, days_to_earnings=10, nifty_above_20_ema=False),
        current_time=time(9, 40),
    )
    assert res_regime_fallback.trade_type == TradeType.INTRADAY

    # 12:30 IST lunch dead zone & 14:40 IST post-cutoff return IGNORE
    assert classifier.classify(_snap(), current_time=time(12, 30)).trade_type == TradeType.IGNORE
    assert classifier.classify(_snap(), current_time=time(14, 40)).trade_type == TradeType.IGNORE

    # Price outside ₹100–₹1,850 or volume < 5,00,000 returns IGNORE
    assert classifier.classify(_snap(ltp=95.0), current_time=time(9, 40)).trade_type == TradeType.IGNORE
    assert classifier.classify(_snap(ltp=1900.0), current_time=time(9, 40)).trade_type == TradeType.IGNORE
    assert (
        classifier.classify(_snap(avg_daily_volume=450_000), current_time=time(9, 40)).trade_type
        == TradeType.IGNORE
    )


def test_anti_loss_guard_rules() -> None:
    """Gate 3 AntiLossGuard enforces ADR/ATR stop caps, fee drag, net R:R, and circuit breakers."""
    guard = AntiLossGuard(RiskConfig())

    # 1x ADR stop filter (15 > 12 rejected for standard, <= 1.5*12=18 allowed for EP)
    ok, reason, _ = guard.validate_proposal(
        TradeType.SWING,
        entry=500.0,
        stop_loss=485.0,
        target=590.0,
        adr_points=12.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
        is_episodic_pivot=False,
    )
    assert not ok
    assert "1.0x adr" in reason.lower()

    ok_ep, _, qty_ep = guard.validate_proposal(
        TradeType.SWING,
        entry=500.0,
        stop_loss=485.0,
        target=590.0,
        adr_points=12.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
        is_episodic_pivot=True,
    )
    assert ok_ep
    assert qty_ep == 3

    # Fee drag > 20% rejected (MIS fee 13.20 / gross 56.0 = 23.57%)
    ok_fee, reason_fee, _ = guard.validate_proposal(
        TradeType.INTRADAY,
        entry=500.0,
        stop_loss=492.0,
        target=508.0,
        adr_points=12.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
    )
    assert not ok_fee
    assert "fee drag" in reason_fee.lower()

    # Net R:R < 2.0 (MIS) and < 2.5 (CNC) rejected
    ok_mis_rr, reason_mis_rr, _ = guard.validate_proposal(
        TradeType.INTRADAY,
        entry=500.0,
        stop_loss=492.0,
        target=521.0,
        adr_points=12.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
    )
    assert not ok_mis_rr
    assert "2.0" in reason_mis_rr

    ok_cnc_rr, reason_cnc_rr, _ = guard.validate_proposal(
        TradeType.SWING,
        entry=500.0,
        stop_loss=490.0,
        target=568.0,
        adr_points=12.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
    )
    assert not ok_cnc_rr
    assert "2.5" in reason_cnc_rr

    # Valid ₹500 MIS trade: entry=500.0, sl=492.0, target=530.0, adr_points=12.0 -> qty=7, net R:R >= 2.0
    ok_valid, _, qty_valid = guard.validate_proposal(
        TradeType.INTRADAY,
        entry=500.0,
        stop_loss=492.0,
        target=530.0,
        adr_points=12.0,
        daily_realized_loss=0.0,
        consecutive_losses=0,
        open_positions=0,
        peak_equity=2000.0,
        current_equity=2000.0,
    )
    assert ok_valid
    assert qty_valid == 7
    metrics = guard.compute_metrics(TradeType.INTRADAY, 500.0, 492.0, 530.0, qty_valid)
    assert metrics["fee"] == 13.20
    assert metrics["net_rr"] >= 2.0

    # Circuit breakers: daily loss >= ₹100, consecutive losses >= 2, max open positions >= 1, -15% drawdown
    ok_loss, _, _ = guard.validate_proposal(
        TradeType.INTRADAY, 500.0, 492.0, 530.0, 12.0, 100.0, 0, 0
    )
    assert not ok_loss

    ok_consec, _, _ = guard.validate_proposal(
        TradeType.INTRADAY, 500.0, 492.0, 530.0, 12.0, 0.0, 2, 0
    )
    assert not ok_consec

    ok_open, _, _ = guard.validate_proposal(
        TradeType.INTRADAY, 500.0, 492.0, 530.0, 12.0, 0.0, 0, 1
    )
    assert not ok_open

    ok_dd, reason_dd, _ = guard.validate_proposal(
        TradeType.INTRADAY,
        500.0,
        492.0,
        530.0,
        12.0,
        0.0,
        0,
        0,
        peak_equity=2000.0,
        current_equity=1700.0,
    )
    assert not ok_dd
    assert "drawdown" in reason_dd.lower()


@pytest.mark.asyncio
async def test_end_to_end_paper_breakout_to_telegram_and_approve(
    monkeypatch: pytest.MonkeyPatch,
    fake_ptb_app: FakePTBApplication,
) -> None:
    """Full paper ORB breakout flow: candle -> scanner -> Gemini -> Telegram -> approve -> 409 dup."""
    settings = _make_settings(
        paper_trading=True,
        api_bearer_token="test-secret",
        telegram_bot_token="123:abc",
        telegram_allowed_user_id=999001,
        max_slippage_pct=0.5,
        cooldown_minutes=15,
        proposal_ttl_seconds=60,
    )
    sb = MockSupabaseClient()
    _seed_reliance_watchlist(sb)

    tech_prediction = TechnicalPrediction(
        approved=True,
        side="BUY",
        strategy_name="ORB",
        confidence=0.88,
        entry_price=504.0,
        stop_loss=496.0,
        target_price=530.0,
        nifty_trend="BULLISH",
        setup_quality="CLEAN_BREAKOUT",
        summary="Clean 09:35 ORB breakout above ORH 502.0 and VWAP on 4x volume.",
        support_level=496.0,
        resistance_level=530.0,
    )
    news_result = NewsSentimentResult(
        approved=True,
        sentiment="NEUTRAL",
        risk_flag="NONE",
        headlines=["Reliance Retail expands store network in Q3"],
        summary="No adverse earnings or regulatory news detected.",
    )
    gemini_client, generate_mock = _make_mock_gemini_client(
        tech_prediction, news_result
    )

    app = create_app(settings=settings, supabase_client=sb)

    async with app.router.lifespan_context(app):
        app.state.pipeline._gemini_client = gemini_client
        _seed_rulebook_market_context(app.state.upstox_feed)
        monkeypatch.setattr(
            app.state.pipeline,
            "_fetch_stock_headlines",
            AsyncMock(return_value=["Reliance Retail expands store network in Q3"]),
        )

        # Inject 24 baseline 1m candles + 1 strong 09:35 ORB breakout candle
        for candle in _build_breakout_sequence():
            await app.state.upstox_feed.inject_closed_candle(
                "NSE_EQ|INE002A01018", candle
            )

        assert app.state.upstox_feed.get_opening_range("NSE_EQ|INE002A01018") == (
            502.0,
            496.0,
        )
        assert (
            app.state.upstox_feed.get_intraday_rvol(
                "NSE_EQ|INE002A01018", datetime(2026, 11, 30, 9, 35, 0, tzinfo=IST)
            )
            >= 2.5
        )

        # 1. Proposal persisted in MockSupabase
        proposals = sb.tables["trade_proposals"]
        assert len(proposals) == 1
        proposal = proposals[0]
        proposal_id = proposal["id"]
        assert proposal["status"] == "PENDING_APPROVAL"
        assert proposal["symbol"] == "RELIANCE"
        assert proposal["side"] == "BUY"
        assert proposal["trade_type"] == "INTRADAY"
        assert proposal["product_type"] == "MIS"
        assert proposal["strategy_name"] == "ORB"
        assert proposal["quantity"] == 7
        assert proposal["estimated_fees"] == 13.06
        assert proposal["net_risk_reward"] >= 2.0

        reasoning = proposal["agent_reasoning"]
        assert set(reasoning.keys()) == {"scanner", "technical", "news", "risk"}
        assert reasoning["scanner"]["symbol"] == "RELIANCE"
        assert reasoning["scanner"]["strategy_name"] == "ORB"
        assert reasoning["technical"]["setup_quality"] == "CLEAN_BREAKOUT"
        assert reasoning["news"]["risk_flag"] == "NONE"
        assert reasoning["risk"]["approved"] is True

        expires_at = _parse_iso_datetime(proposal["expires_at"])
        assert expires_at is not None
        assert expires_at > now_utc()
        assert generate_mock.await_count == 2

        # 2. TelegramNotifier sent interactive card with INTRADAY, MIS, ORB, and approve/reject buttons
        assert len(fake_ptb_app.bot.sent_messages) == 1
        sent_card = fake_ptb_app.bot.sent_messages[0]
        assert sent_card["chat_id"] == 999001
        assert "INTRADAY" in sent_card["text"]
        assert "MIS" in sent_card["text"]
        assert "ORB" in sent_card["text"]
        button_row = sent_card["reply_markup"].inline_keyboard[0]
        callback_datas = [btn.callback_data for btn in button_row]
        assert callback_datas == [f"approve:{proposal_id}", f"reject:{proposal_id}"]

        # 3. Cooldown blocks immediate second breakout candle 1 minute later
        second_breakout = Candle(
            timestamp=datetime(2026, 11, 30, 9, 36, 0, tzinfo=IST),
            open=504.0,
            high=505.5,
            low=503.8,
            close=505.0,
            volume=60_000,
        )
        await app.state.upstox_feed.inject_closed_candle(
            "NSE_EQ|INE002A01018", second_breakout
        )
        assert len(sb.tables["trade_proposals"]) == 1
        assert generate_mock.await_count == 2

        # 4. Unauthorized Telegram callback is rejected and leaves proposal PENDING_APPROVAL
        unauth_update, unauth_query = _make_telegram_callback_update(
            user_id=111111,
            data=f"approve:{proposal_id}",
            message_html=sent_card["text"],
        )
        await app.state.notifier._handle_callback(unauth_update, None)
        unauth_query.answer.assert_awaited_once_with(
            "Unauthorized user", show_alert=True
        )
        assert sb.tables["trade_proposals"][0]["status"] == "PENDING_APPROVAL"
        assert len(sb.tables["executed_trades"]) == 0

        # 5. Authorized Telegram callback approves proposal and records paper MIS ORB trade
        auth_update, auth_query = _make_telegram_callback_update(
            user_id=999001,
            data=f"approve:{proposal_id}",
            message_html=sent_card["text"],
        )
        await app.state.notifier._handle_callback(auth_update, None)

        assert sb.tables["trade_proposals"][0]["status"] == "APPROVED"
        assert sb.tables["trade_proposals"][0]["decided_via"] == "TELEGRAM"
        assert sb.tables["trade_proposals"][0]["decided_at"] is not None

        executed = sb.tables["executed_trades"]
        assert len(executed) == 1
        assert executed[0]["proposal_id"] == proposal_id
        assert executed[0]["is_paper_trade"] is True
        assert executed[0]["product_type"] == "MIS"
        assert executed[0]["strategy_name"] == "ORB"
        assert str(executed[0]["groww_order_id"]).startswith("PAPER-")
        assert executed[0]["status"] == "OPEN"
        assert sb.tables["system_state"][0]["daily_intraday_entries"] == 1

        auth_query.edit_message_text.assert_awaited_once()
        edited_text = auth_query.edit_message_text.await_args.kwargs["text"]
        assert "APPROVED" in edited_text

        # Duplicate API approve -> 409
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            dup_resp = await client.post(
                f"/api/proposals/{proposal_id}/approve",
                headers={"Authorization": "Bearer test-secret"},
                json={"decided_via": "DASHBOARD"},
            )
        assert dup_resp.status_code == 409
        assert len(sb.tables["executed_trades"]) == 1

        # Also verify direct process_proposal_decision raises 409 on already-approved proposal
        with pytest.raises(Exception) as exc_info:
            await process_proposal_decision(
                app.state,
                proposal_id=proposal_id,
                action="approve",
                decided_via="TELEGRAM",
            )
        assert getattr(exc_info.value, "status_code", None) == 409


@pytest.mark.asyncio
async def test_scheduler_1505_square_off_and_breakeven_lock() -> None:
    """Scheduler locks breakeven at +1.5R and auto-squares off MIS trades at 15:05 IST."""
    settings = _make_settings(paper_trading=True)
    sb = MockSupabaseClient()
    _seed_reliance_watchlist(sb)

    sb.table("executed_trades").insert(
        {
            "symbol": "RELIANCE",
            "upstox_key": "NSE_EQ|INE002A01018",
            "groww_symbol": "NSE-RELIANCE",
            "side": "BUY",
            "trade_type": "INTRADAY",
            "product_type": "MIS",
            "strategy_name": "ORB",
            "quantity": 7,
            "entry_price": 500.0,
            "stop_loss": 493.0,
            "initial_stop_loss": 493.0,
            "target_price": 525.0,
            "estimated_fees": 13.20,
            "breakeven_locked": False,
            "is_paper_trade": True,
            "status": "OPEN",
            "executed_at": now_utc().isoformat(),
        }
    ).execute()

    upstox_feed = UpstoxFeedManager(settings)
    upstox_feed._latest_ltp["NSE_EQ|INE002A01018"] = 511.0
    upstox_feed._latest_ltp_ts["NSE_EQ|INE002A01018"] = now_ist()

    groww_exec = GrowwExecutor(settings, supabase_client=sb)
    notifications: list[str] = []

    async def _capture_notify(msg: str) -> None:
        notifications.append(msg)

    scheduler = MarketScheduler(
        settings,
        upstox_feed,
        groww_exec,
        supabase_client=sb,
        on_status_notify=_capture_notify,
    )

    # +1.5R reached: (511 - 500) = 11.0 >= 1.5 * (500 - 493) = 10.5 -> SL moved to 500 + 13.20/7 = 501.89
    await scheduler.monitor_open_positions()
    trade = sb.tables["executed_trades"][0]
    assert trade["breakeven_locked"] is True
    assert trade["stop_loss"] == 501.89
    assert trade["status"] == "OPEN"

    # 15:05 IST auto square-off closes MIS position and books positive daily PnL
    await scheduler.mis_auto_square_off()
    closed_trade = sb.tables["executed_trades"][0]
    assert closed_trade["status"] == "CLOSED"
    assert closed_trade["exit_reason"] == "EOD_1505_AUTO_SQUAREOFF"
    assert closed_trade["pnl"] == 63.8
    assert sb.tables["system_state"][0]["daily_realized_pnl"] > 0
    assert any("15:05 MIS Auto Square-Off" in msg for msg in notifications)


@pytest.mark.asyncio
async def test_api_system_pause_resume_and_telegram_commands(
    fake_ptb_app: FakePTBApplication,
) -> None:
    """System pause/resume endpoints enforce Bearer auth, update /api/health, and work via Telegram."""
    settings = _make_settings(
        paper_trading=True,
        api_bearer_token="test-secret",
        telegram_bot_token="123:abc",
        telegram_allowed_user_id=999001,
    )
    sb = MockSupabaseClient()
    app = create_app(settings=settings, supabase_client=sb)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            unauth_pause = await client.post("/api/system/pause")
            assert unauth_pause.status_code == 401

            pause_resp = await client.post(
                "/api/system/pause",
                headers={"Authorization": "Bearer test-secret"},
                json={"reason": "Manual risk check"},
            )
            assert pause_resp.status_code == 200
            assert pause_resp.json()["trading_mode"] == "PAUSED"
            assert sb.tables["system_state"][0]["trading_mode"] == "PAUSED"

            health_paused = await client.get("/api/health")
            assert health_paused.status_code == 200
            assert health_paused.json()["trading_mode"] == "PAUSED"

            resume_resp = await client.post(
                "/api/system/resume",
                headers={"Authorization": "Bearer test-secret"},
            )
            assert resume_resp.status_code == 200
            assert resume_resp.json()["trading_mode"] == "ACTIVE"
            assert sb.tables["system_state"][0]["trading_mode"] == "ACTIVE"

        # Verify Telegram /pause, /status, /resume commands
        unauth_upd, unauth_msg = _make_telegram_command_update(user_id=111111)
        await app.state.notifier._handle_pause_command(unauth_upd, None)
        unauth_msg.reply_text.assert_awaited_once_with("Unauthorized user")
        assert sb.tables["system_state"][0]["trading_mode"] == "ACTIVE"

        auth_pause_upd, auth_pause_msg = _make_telegram_command_update(user_id=999001)
        await app.state.notifier._handle_pause_command(auth_pause_upd, None)
        assert sb.tables["system_state"][0]["trading_mode"] == "PAUSED"
        assert "PAUSED" in auth_pause_msg.reply_text.await_args.args[0]

        auth_status_upd, auth_status_msg = _make_telegram_command_update(user_id=999001)
        await app.state.notifier._handle_status_command(auth_status_upd, None)
        assert "PAUSED" in auth_status_msg.reply_text.await_args.args[0]

        auth_resume_upd, auth_resume_msg = _make_telegram_command_update(user_id=999001)
        await app.state.notifier._handle_resume_command(auth_resume_upd, None)
        assert sb.tables["system_state"][0]["trading_mode"] == "ACTIVE"
        assert "ACTIVE" in auth_resume_msg.reply_text.await_args.args[0]


def test_api_approve_slippage_guard_aborts(fake_ptb_app: FakePTBApplication) -> None:
    """Approval aborts with 409 and marks FAILED when live LTP exceeds max_slippage_pct."""
    settings = _make_settings(max_slippage_pct=0.5, api_bearer_token="test-secret")
    sb = MockSupabaseClient()
    proposal = _seed_pending_proposal(sb, entry_price=504.0)
    proposal_id = proposal["id"]

    app = create_app(settings=settings, supabase_client=sb)
    with TestClient(app) as client:
        # Inject LTP 512.0 (~1.59% slippage > 0.5% threshold)
        app.state.upstox_feed._latest_ltp["NSE_EQ|INE002A01018"] = 512.0

        resp = client.post(
            f"/api/proposals/{proposal_id}/approve",
            headers={"Authorization": "Bearer test-secret"},
            json={"decided_via": "DASHBOARD"},
        )

    assert resp.status_code == 409
    assert "slippage" in resp.json()["detail"].lower()
    assert sb.tables["trade_proposals"][0]["status"] == "FAILED"
    assert len(sb.tables["executed_trades"]) == 0


def test_api_approve_expired_proposal_returns_410(
    fake_ptb_app: FakePTBApplication,
) -> None:
    """Expired PENDING_APPROVAL proposal returns 410 Gone and transitions to EXPIRED."""
    settings = _make_settings(api_bearer_token="test-secret")
    sb = MockSupabaseClient()
    proposal = _seed_pending_proposal(
        sb, expires_at=now_utc() - timedelta(seconds=15)
    )
    proposal_id = proposal["id"]

    app = create_app(settings=settings, supabase_client=sb)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/proposals/{proposal_id}/approve",
            headers={"Authorization": "Bearer test-secret"},
            json={"decided_via": "DASHBOARD"},
        )

    assert resp.status_code == 410
    assert sb.tables["trade_proposals"][0]["status"] == "EXPIRED"
    assert len(sb.tables["executed_trades"]) == 0


def test_api_reject_and_bearer_auth(fake_ptb_app: FakePTBApplication) -> None:
    """Bearer auth rejects missing/wrong tokens with 401; reject & health endpoints succeed."""
    settings = _make_settings(paper_trading=True, api_bearer_token="test-secret")
    sb = MockSupabaseClient()
    _seed_reliance_watchlist(sb)
    proposal = _seed_pending_proposal(sb)
    proposal_id = proposal["id"]

    app = create_app(settings=settings, supabase_client=sb)
    with TestClient(app) as client:
        missing_auth = client.post(f"/api/proposals/{proposal_id}/reject")
        assert missing_auth.status_code == 401

        wrong_auth = client.post(
            f"/api/proposals/{proposal_id}/reject",
            headers={"Authorization": "Bearer wrong-secret"},
        )
        assert wrong_auth.status_code == 401

        reject_resp = client.post(
            f"/api/proposals/{proposal_id}/reject",
            headers={"Authorization": "Bearer test-secret"},
            json={"decided_via": "DASHBOARD"},
        )
        assert reject_resp.status_code == 200
        reject_body = reject_resp.json()
        assert reject_body["status"] == "REJECTED"
        assert reject_body["proposal_id"] == proposal_id
        assert sb.tables["trade_proposals"][0]["status"] == "REJECTED"
        assert sb.tables["trade_proposals"][0]["decided_via"] == "DASHBOARD"

        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        health_body = health_resp.json()
        assert health_body["status"] == "ok"
        assert health_body["paper_trading"] is True
        assert health_body["active_watchlist_count"] == 1

        assert client.head("/api/health").status_code == 200
        assert client.get("/").status_code == 200
        assert client.head("/").status_code == 200


@pytest.mark.asyncio
async def test_symbol_sync_matches_by_isin() -> None:
    """sync_watchlist_symbols matches active watchlist rows by ISIN from Upstox gzip + Groww CSV."""
    sb = MockSupabaseClient()
    active_row = (
        sb.table("watchlist")
        .insert(
            {
                "symbol": "RELIANCE",
                "isin": "INE002A01018",
                "upstox_key": None,
                "groww_symbol": None,
                "is_active": True,
            }
        )
        .execute()
        .data[0]
    )
    inactive_row = (
        sb.table("watchlist")
        .insert(
            {
                "symbol": "TCS",
                "isin": "INE467B01029",
                "upstox_key": None,
                "groww_symbol": None,
                "is_active": False,
            }
        )
        .execute()
        .data[0]
    )

    upstox_payload = gzip.compress(
        json.dumps(
            [
                {
                    "segment": "NSE_EQ",
                    "instrument_type": "EQ",
                    "isin": "INE002A01018",
                    "instrument_key": "NSE_EQ|INE002A01018",
                },
                {
                    "segment": "NSE_FO",
                    "instrument_type": "FUT",
                    "isin": "INE002A01018",
                    "instrument_key": "NSE_FO|12345",
                },
                {
                    "segment": "NSE_EQ",
                    "instrument_type": "EQ",
                    "isin": "INE467B01029",
                    "instrument_key": "NSE_EQ|INE467B01029",
                },
            ]
        ).encode("utf-8")
    )
    groww_csv = "\n".join(
        [
            "exchange,segment,instrument_type,isin,groww_symbol,trading_symbol",
            "NSE,CASH,EQ,INE002A01018,NSE-RELIANCE,RELIANCE",
            "BSE,CASH,EQ,INE002A01018,BSE-RELIANCE,RELIANCE",
            "NSE,CASH,EQ,INE467B01029,NSE-TCS,TCS",
        ]
    )

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == UPSTOX_INSTRUMENTS_URL:
            return httpx.Response(200, content=upstox_payload)
        if url == GROWW_INSTRUMENTS_URL:
            return httpx.Response(200, text=groww_csv)
        return httpx.Response(404, text="Not Found")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_transport)
    ) as http_client:
        counts = await sync_watchlist_symbols(
            supabase_client=sb, http_client=http_client
        )

    assert counts == {
        "active_count": 1,
        "matched_upstox": 1,
        "matched_groww": 1,
        "updated": 1,
    }

    rows_by_id = {row["id"]: row for row in sb.tables["watchlist"]}
    assert rows_by_id[active_row["id"]]["upstox_key"] == "NSE_EQ|INE002A01018"
    assert rows_by_id[active_row["id"]]["groww_symbol"] == "NSE-RELIANCE"
    assert rows_by_id[inactive_row["id"]]["upstox_key"] is None
    assert rows_by_id[inactive_row["id"]]["groww_symbol"] is None


@pytest.mark.asyncio
async def test_seed_nifty200_watchlist_preserves_existing_and_maps() -> None:
    """seed_nifty200_watchlist bulk-upserts Nifty 200 EQ constituents and preserves existing is_active."""
    sb = MockSupabaseClient()
    preexisting_tcs = (
        sb.table("watchlist")
        .insert(
            {
                "symbol": "TCS",
                "company_name": "Tata Consultancy Services Ltd.",
                "isin": "INE467B01029",
                "is_active": False,
                "is_nifty_200": False,
            }
        )
        .execute()
        .data[0]
    )

    nifty200_csv = "\n".join(
        [
            "Company Name,Industry,Symbol,Series,ISIN Code",
            "Reliance Industries Ltd.,Oil Gas & Consumable Fuels,RELIANCE,EQ,INE002A01018",
            "HDFC Bank Ltd.,Financial Services,HDFCBANK,EQ,INE040A01034",
            "Tata Consultancy Services Ltd.,Information Technology,TCS,EQ,INE467B01029",
        ]
    )
    upstox_payload = gzip.compress(
        json.dumps(
            [
                {
                    "segment": "NSE_EQ",
                    "instrument_type": "EQ",
                    "isin": "INE002A01018",
                    "instrument_key": "NSE_EQ|INE002A01018",
                    "trading_symbol": "RELIANCE",
                },
                {
                    "segment": "NSE_EQ",
                    "instrument_type": "EQ",
                    "isin": "INE040A01034",
                    "instrument_key": "NSE_EQ|INE040A01034",
                    "trading_symbol": "HDFCBANK",
                },
                {
                    "segment": "NSE_EQ",
                    "instrument_type": "EQ",
                    "isin": "INE467B01029",
                    "instrument_key": "NSE_EQ|INE467B01029",
                    "trading_symbol": "TCS",
                },
            ]
        ).encode("utf-8")
    )
    groww_csv = "\n".join(
        [
            "exchange,segment,instrument_type,isin,groww_symbol,trading_symbol",
            "NSE,CASH,EQ,INE002A01018,NSE-RELIANCE,RELIANCE",
            "NSE,CASH,EQ,INE040A01034,NSE-HDFCBANK,HDFCBANK",
            "NSE,CASH,EQ,INE467B01029,NSE-TCS,TCS",
        ]
    )

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == NIFTY_200_CSV_URL:
            return httpx.Response(200, text=nifty200_csv)
        if url == UPSTOX_INSTRUMENTS_URL:
            return httpx.Response(200, content=upstox_payload)
        if url == GROWW_INSTRUMENTS_URL:
            return httpx.Response(200, text=groww_csv)
        return httpx.Response(404, text="Not Found")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_transport)
    ) as mock_client:
        counts = await seed_nifty200_watchlist(
            supabase_client=sb, http_client=mock_client
        )

    assert counts == {
        "constituents": 3,
        "matched_upstox": 3,
        "matched_groww": 3,
        "upserted": 3,
    }
    assert len(sb.tables["watchlist"]) == 3

    rows_by_symbol = {row["symbol"]: row for row in sb.tables["watchlist"]}
    for sym, expected_isin, expected_key, expected_groww in (
        ("RELIANCE", "INE002A01018", "NSE_EQ|INE002A01018", "NSE-RELIANCE"),
        ("HDFCBANK", "INE040A01034", "NSE_EQ|INE040A01034", "NSE-HDFCBANK"),
    ):
        row = rows_by_symbol[sym]
        assert row["isin"] == expected_isin
        assert row["is_active"] is True
        assert row["is_nifty_200"] is True
        assert row["upstox_key"] == expected_key
        assert row["groww_symbol"] == expected_groww
        assert row["is_frozen"] is False
        assert row["id"]
        assert row["created_at"]
        assert row["updated_at"]

    tcs_row = rows_by_symbol["TCS"]
    assert tcs_row["id"] == preexisting_tcs["id"]
    assert tcs_row["is_active"] is False
    assert tcs_row["is_nifty_200"] is True
    assert tcs_row["upstox_key"] == "NSE_EQ|INE467B01029"
    assert tcs_row["groww_symbol"] == "NSE-TCS"


@pytest.mark.asyncio
async def test_two_stage_screener_filters_price_volume_adr_and_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-stage screener filters price/frozen/ADV/ADR, computes prev_close=ltp-net_change, caps, and drives market_open."""
    settings = _make_settings(
        screener_enabled=True,
        screener_max_active_keys=3,
        min_stock_price=100.0,
        max_stock_price=1850.0,
        min_avg_daily_volume=500_000,
        upstox_analytics_token="test-token",
    )
    sb = MockSupabaseClient()
    candidates = [
        ("PENNY", "INE001", "NSE_EQ|INE001", False),
        ("EXPENSIVE", "INE002", "NSE_EQ|INE002", False),
        ("FROZEN", "INE003", "NSE_EQ|INE003", True),
        ("LOWVOL", "INE004", "NSE_EQ|INE004", False),
        ("LOWADR", "INE005", "NSE_EQ|INE005", False),
        ("WIN1", "INE006", "NSE_EQ|INE006", False),
        ("WIN2", "INE007", "NSE_EQ|INE007", False),
        ("WIN3", "INE008", "NSE_EQ|INE008", False),
        ("WIN4", "INE009", "NSE_EQ|INE009", False),
    ]
    for sym, isin, upstox_key, is_frozen in candidates:
        sb.table("watchlist").insert(
            {
                "symbol": sym,
                "isin": isin,
                "upstox_key": upstox_key,
                "groww_symbol": f"NSE-{sym}",
                "is_active": True,
                "is_nifty_200": True,
                "is_frozen": is_frozen,
            }
        ).execute()

    # Upstox v2 quotes omit `prev_close` and set `ohlc.close == last_price` so
    # `prev_close` must be derived from `last_price - net_change`.
    v2_quotes: dict[str, dict[str, Any]] = {
        "NSE_EQ|INE001": {
            "instrument_token": "NSE_EQ|INE001",
            "last_price": 85.0,
            "net_change": 5.0,
            "ohlc": {"open": 84.0, "high": 86.0, "low": 82.0, "close": 85.0},
            "volume": 2_000_000,
        },
        "NSE_EQ|INE002": {
            "instrument_token": "NSE_EQ|INE002",
            "last_price": 2100.0,
            "net_change": 50.0,
            "ohlc": {"open": 2080.0, "high": 2120.0, "low": 2060.0, "close": 2100.0},
            "volume": 2_000_000,
        },
        "NSE_EQ|INE004": {
            "instrument_token": "NSE_EQ|INE004",
            "last_price": 412.0,
            "net_change": 12.0,
            "ohlc": {"open": 408.0, "high": 416.0, "low": 404.0, "close": 412.0},
            "volume": 600_000,
        },
        "NSE_EQ|INE005": {
            "instrument_token": "NSE_EQ|INE005",
            "last_price": 612.0,
            "net_change": 12.0,
            "ohlc": {"open": 606.0, "high": 615.0, "low": 605.0, "close": 612.0},
            "volume": 1_200_000,
        },
        "NSE_EQ|INE006": {
            "instrument_token": "NSE_EQ|INE006",
            "last_price": 520.0,
            "net_change": 20.0,
            "ohlc": {"open": 515.0, "high": 526.0, "low": 510.0, "close": 520.0},
            "volume": 3_000_000,
        },
        "NSE_EQ|INE007": {
            "instrument_token": "NSE_EQ|INE007",
            "last_price": 310.0,
            "net_change": 10.0,
            "ohlc": {"open": 306.0, "high": 312.0, "low": 303.0, "close": 310.0},
            "volume": 1_800_000,
        },
        "NSE_EQ|INE008": {
            "instrument_token": "NSE_EQ|INE008",
            "last_price": 204.0,
            "net_change": 4.0,
            "ohlc": {"open": 202.0, "high": 205.0, "low": 201.0, "close": 204.0},
            "volume": 1_000_000,
        },
        "NSE_EQ|INE009": {
            "instrument_token": "NSE_EQ|INE009",
            "last_price": 150.75,
            "net_change": 0.75,
            "ohlc": {"open": 150.3, "high": 151.5, "low": 150.0, "close": 150.75},
            "volume": 600_000,
        },
    }

    daily_specs: dict[str, tuple[float, float, float, int]] = {
        "NSE_EQ|INE004": (400.0, 406.0, 396.0, 350_000),   # ADV < 500_000 -> pruned
        "NSE_EQ|INE005": (600.0, 601.5, 599.5, 1_200_000), # ADR ~ 0.33% < 1.0% -> pruned
        "NSE_EQ|INE006": (500.0, 510.0, 495.0, 1_500_000), # ADR 3.0%, ADV 1.5M
        "NSE_EQ|INE007": (300.0, 305.0, 298.0, 1_200_000), # ADR 2.33%, ADV 1.2M
        "NSE_EQ|INE008": (200.0, 202.0, 199.0, 900_000),   # ADR 1.5%, ADV 900K
        "NSE_EQ|INE009": (150.0, 151.2, 149.4, 700_000),   # ADR 1.2%, ADV 700K -> capped out
    }

    def _build_daily_bars(
        close_p: float, high_p: float, low_p: float, vol: int, days: int = 25
    ) -> list[Candle]:
        start = datetime(2026, 10, 15, 9, 15, 0, tzinfo=IST)
        return [
            Candle(
                timestamp=start + timedelta(days=idx),
                open=close_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=vol,
            )
            for idx in range(days)
        ]

    async def _mock_fetch_historical(
        upstox_key: str,
        interval: str = "5minute",
        count: int = 30,
        client: httpx.AsyncClient | None = None,
    ) -> list[Candle]:
        assert interval == "day"
        if upstox_key == NIFTY_50_KEY:
            start = datetime(2026, 9, 1, 9, 15, 0, tzinfo=IST)
            return [
                Candle(
                    timestamp=start + timedelta(days=idx),
                    open=24000.0 + idx * 10.0,
                    high=24050.0 + idx * 10.0,
                    low=23980.0 + idx * 10.0,
                    close=24030.0 + idx * 10.0,
                    volume=0,
                )
                for idx in range(55)
            ]
        spec = daily_specs.get(upstox_key)
        if spec is None:
            return []
        return _build_daily_bars(*spec)

    upstox_feed = UpstoxFeedManager(settings)
    batch_quote_mock = AsyncMock(return_value=v2_quotes)
    monkeypatch.setattr(upstox_feed, "fetch_batch_quotes", batch_quote_mock)
    monkeypatch.setattr(upstox_feed, "fetch_historical_candles", _mock_fetch_historical)

    # Verify Stage 1 filters out < 100, > 1850, and frozen, and derives prev_close = ltp - net_change
    stage1 = await upstox_feed.screen_stocks_in_play(
        sb.tables["watchlist"], max_candidates=6
    )
    requested_keys = batch_quote_mock.await_args.args[0]
    assert "NSE_EQ|INE003" not in requested_keys
    stage1_symbols = [item["symbol"] for item in stage1]
    assert "PENNY" not in stage1_symbols
    assert "EXPENSIVE" not in stage1_symbols
    assert "FROZEN" not in stage1_symbols
    win1_stage1 = next(item for item in stage1 if item["symbol"] == "WIN1")
    # prev_close = 520 - 20 = 500 -> gap_pct = (515 - 500) / 500 * 100 = 3.0%
    assert win1_stage1["gap_pct"] == pytest.approx(3.0, rel=1e-3)
    assert stage1_symbols.index("WIN1") < stage1_symbols.index("WIN2")
    assert stage1_symbols.index("WIN2") < stage1_symbols.index("WIN3")
    assert stage1_symbols.index("WIN3") < stage1_symbols.index("WIN4")

    groww_exec = GrowwExecutor(settings, supabase_client=sb)
    scheduler = MarketScheduler(
        settings,
        upstox_feed,
        groww_exec,
        supabase_client=sb,
    )

    summary = await scheduler.run_two_stage_screener()
    assert summary["universe_count"] == 9
    assert summary["stage1_count"] == 6
    assert summary["finalist_count"] == 3
    assert summary["top_symbols"] == ["WIN1", "WIN2", "WIN3"]
    assert scheduler.screened_keys_count == 3

    lowvol_stats = upstox_feed.get_daily_stats("NSE_EQ|INE004")
    lowadr_stats = upstox_feed.get_daily_stats("NSE_EQ|INE005")
    assert lowvol_stats is not None and lowvol_stats.avg_daily_volume_20 == 350_000
    assert lowadr_stats is not None and lowadr_stats.adr_pct < 1.0

    # Verify market_open() subscribes ONLY the 3 screened finalists
    monkeypatch.setattr(
        "app.scheduler.is_nse_trading_day",
        lambda *_args, **_kwargs: (True, "NSE trading day"),
    )
    start_mock = AsyncMock()
    monkeypatch.setattr(upstox_feed, "start", start_mock)

    await scheduler.market_open()
    start_mock.assert_awaited_once()
    subscribed_keys = start_mock.await_args.args[0]
    assert subscribed_keys == ["NSE_EQ|INE006", "NSE_EQ|INE007", "NSE_EQ|INE008"]
    assert len(subscribed_keys) == scheduler.screened_keys_count == 3
    assert scheduler.market_session_active is True


def test_api_sync_nifty200_and_screener_refresh(
    monkeypatch: pytest.MonkeyPatch,
    fake_ptb_app: FakePTBApplication,
) -> None:
    """Nifty 200 sync and screener refresh endpoints enforce Bearer auth and expose screened_keys_count."""
    settings = _make_settings(paper_trading=True, api_bearer_token="test-secret")
    sb = MockSupabaseClient()

    sync_mock = AsyncMock(
        return_value={
            "constituents": 200,
            "matched_upstox": 198,
            "matched_groww": 197,
            "upserted": 200,
        }
    )
    monkeypatch.setattr("app.main.seed_nifty200_watchlist", sync_mock)

    app = create_app(settings=settings, supabase_client=sb)
    with TestClient(app) as client:
        assert client.post("/api/watchlist/sync-nifty200").status_code == 401
        assert (
            client.post(
                "/api/watchlist/sync-nifty200",
                headers={"Authorization": "Bearer wrong-secret"},
            ).status_code
            == 401
        )
        assert client.post("/api/screener/refresh").status_code == 401
        assert (
            client.post(
                "/api/screener/refresh",
                headers={"Authorization": "Bearer wrong-secret"},
            ).status_code
            == 401
        )

        sync_resp = client.post(
            "/api/watchlist/sync-nifty200",
            headers={"Authorization": "Bearer test-secret"},
        )
        assert sync_resp.status_code == 200
        assert sync_resp.json() == {
            "status": "ok",
            "constituents": 200,
            "matched_upstox": 198,
            "matched_groww": 197,
            "upserted": 200,
        }
        sync_mock.assert_awaited_once_with(supabase_client=sb)

        async def _fake_run_screener() -> dict[str, Any]:
            app.state.scheduler._screened_symbol_map = {
                "NSE_EQ|INE002A01018": "RELIANCE",
                "NSE_EQ|INE040A01034": "HDFCBANK",
            }
            return {
                "universe_count": 200,
                "stage1_count": 80,
                "finalist_count": 2,
                "top_symbols": ["RELIANCE", "HDFCBANK"],
            }

        screener_mock = AsyncMock(side_effect=_fake_run_screener)
        monkeypatch.setattr(
            app.state.scheduler, "run_two_stage_screener", screener_mock
        )

        refresh_resp = client.post(
            "/api/screener/refresh",
            headers={"Authorization": "Bearer test-secret"},
        )
        assert refresh_resp.status_code == 200
        assert refresh_resp.json() == {
            "status": "ok",
            "feed_refreshed": False,
            "universe_count": 200,
            "stage1_count": 80,
            "finalist_count": 2,
            "top_symbols": ["RELIANCE", "HDFCBANK"],
        }
        screener_mock.assert_awaited_once()

        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        health_body = health_resp.json()
        assert "screened_keys_count" in health_body
        assert health_body["screened_keys_count"] == 2


def test_api_radar_developing_setups_and_window(
    monkeypatch: pytest.MonkeyPatch,
    fake_ptb_app: FakePTBApplication,
) -> None:
    """GET /api/radar returns window status, screened symbols, and ranked developing candidates from RAM."""
    settings = _make_settings(paper_trading=True)
    sb = MockSupabaseClient()
    app = create_app(settings=settings, supabase_client=sb)

    midday_tuesday = datetime(2026, 12, 1, 12, 45, 0, tzinfo=IST)
    monkeypatch.setattr("app.engine.radar.now_ist", lambda: midday_tuesday)

    with TestClient(app) as client:
        app.state.scheduler._screened_symbol_map = {
            "NSE_EQ|INE040A01034": "HDFCBANK",
            "NSE_EQ|INE002A01018": "RELIANCE",
        }
        feed = app.state.upstox_feed
        feed.seed_daily_stats(
            "NSE_EQ|INE040A01034",
            DailyStockStats(
                symbol="HDFCBANK",
                upstox_key="NSE_EQ|INE040A01034",
                ltp=880.0,
                prev_close=872.0,
                adr_pct=2.5,
                adr_points=22.0,
                atr_14=20.0,
                avg_daily_volume_20=5_000_000,
                ema_20=870.0,
                sma_50=860.0,
                sma_200=840.0,
                above_50_dma=True,
                above_200_dma=True,
            ),
        )
        feed.seed_daily_stats(
            "NSE_EQ|INE002A01018",
            DailyStockStats(
                symbol="RELIANCE",
                upstox_key="NSE_EQ|INE002A01018",
                ltp=1300.0,
                prev_close=1295.0,
                adr_pct=2.2,
                adr_points=28.0,
                atr_14=26.0,
                avg_daily_volume_20=4_000_000,
                ema_20=1290.0,
                sma_50=1270.0,
                sma_200=1230.0,
                above_50_dma=True,
                above_200_dma=True,
            ),
        )

        # Feed 24 bars for HDFCBANK (warmed up) and 0 bars for RELIANCE (warming up)
        from collections import deque

        bars = deque(
            [
                Candle(
                    timestamp=midday_tuesday - timedelta(minutes=24 - idx),
                    open=878.0,
                    high=881.0,
                    low=877.0,
                    close=880.0,
                    volume=40_000,
                )
                for idx in range(24)
            ],
            maxlen=300,
        )
        feed._candles_1m["NSE_EQ|INE040A01034"] = bars
        feed._latest_ltp["NSE_EQ|INE040A01034"] = 880.0
        feed._session_volume["NSE_EQ|INE040A01034"] = 6_000_000
        feed._latest_ltp["NSE_EQ|INE002A01018"] = 1300.0

        resp = client.get("/api/radar")
        assert resp.status_code == 200
        data = resp.json()

        assert data["market_open_day"] is True
        assert data["window_code"] == "MIDDAY_FREEZE"
        assert data["account_tier"] == "PHASE_1"
        assert data["screened_count"] == 2
        assert data["warmed_up_count"] == 1
        assert data["screened_symbols"] == ["HDFCBANK", "RELIANCE"]
        assert len(data["candidates"]) == 2
        assert data["candidates"][0]["symbol"] == "HDFCBANK"
        assert data["candidates"][0]["likely_side"] in ("BUY", "SELL")
        assert data["candidates"][0]["bars_1m"] == 24
        assert "13:30 IST" in data["candidates"][0]["blocker"]
        assert data["candidates"][1]["symbol"] == "RELIANCE"
        assert data["candidates"][1]["blocker"] == "Warming up (0/21 bars)"


@pytest.mark.asyncio
async def test_pipeline_records_recent_gate3_rejections_in_radar(
    fake_ptb_app: FakePTBApplication,
) -> None:
    """Gate-3 and safety rejections are retained in memory and surfaced in /api/radar."""
    from app.engine.radar import build_radar_snapshot
    from app.models import ScannerTrigger

    settings = _make_settings(paper_trading=True)
    sb = MockSupabaseClient()
    app = create_app(settings=settings, supabase_client=sb)

    with TestClient(app) as client:
        await app.state.groww_exec.update_system_state(
            {"trading_mode": "PAUSED", "paused_reason": "Manual pause check"}
        )
        trigger = ScannerTrigger(
            symbol="TCS",
            isin="INE467B01029",
            upstox_key="NSE_EQ|INE467B01029",
            groww_symbol="NSE-TCS",
            side_bias="BUY",
            trade_type="INTRADAY",
            strategy_name="Institutional VWAP Pullback",
            trigger_price=1500.0,
            vwap=1498.0,
            ema_9=1499.0,
            ema_21=1495.0,
            rsi_14=62.0,
            volume=50_000,
            volume_ma_20=20_000.0,
            volume_ratio=2.5,
            rvol=2.3,
            gap_pct=0.5,
            adr_pct=2.1,
            adr_points=31.0,
            atr_14=29.0,
            triggered_at=now_ist(),
            reasons=["Test trigger"],
        )
        proposal = await app.state.pipeline.evaluate_trigger(trigger)
        assert proposal is None

        radar = build_radar_snapshot(
            settings=settings,
            scheduler=app.state.scheduler,
            upstox_feed=app.state.upstox_feed,
            scanner=app.state.scanner,
            pipeline=app.state.pipeline,
        )
        assert len(radar.recent_rejections) == 1
        assert radar.recent_rejections[0].symbol == "TCS"
        assert radar.recent_rejections[0].stage == "Operational Safety"
        assert "PAUSED" in radar.recent_rejections[0].reason

        resp = client.get("/api/radar")
        assert resp.status_code == 200
        assert resp.json()["recent_rejections"][0]["symbol"] == "TCS"


