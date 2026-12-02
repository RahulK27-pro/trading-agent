"""APScheduler daily market lifecycle orchestration (IST Mon-Fri 08:45 / 09:12 / 09:15 / 09:25-15:25 / 15:05 / 15:30)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from supabase import Client

from app.broker import (
    GrowwExecutor,
    UpstoxFeedManager,
    is_nse_trading_day,
    seed_nifty200_watchlist,
    sync_watchlist_symbols,
)
from app.db import IST, get_supabase, now_ist, now_utc
from app.engine.regime import (
    RegimeAssessment,
    compute_smoothed_breadth,
    evaluate_market_regime,
)

logger = logging.getLogger(__name__)

StatusNotifyCallback = Callable[[str], Awaitable[None]]


def _parse_dt_utc(value: Any) -> datetime | None:
    """Parse an ISO timestamp string or datetime into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _count_trading_days_held(entry_date: date, current_date: date) -> int:
    """Count NSE trading days strictly after ``entry_date`` up to ``current_date``."""
    if current_date <= entry_date:
        return 0
    count = 0
    cursor = entry_date + timedelta(days=1)
    while cursor <= current_date:
        is_trading, _ = is_nse_trading_day(cursor, fetch_remote=False)
        if is_trading:
            count += 1
        cursor += timedelta(days=1)
    return count


class MarketScheduler:
    """Manages pre-market prep, market open feed, position monitoring, square-off, and EOD closeout."""

    def __init__(
        self,
        settings: Any,
        upstox_feed: UpstoxFeedManager,
        groww_exec: GrowwExecutor,
        supabase_client: Client | None = None,
        on_status_notify: StatusNotifyCallback | None = None,
        pipeline: Any | None = None,
    ) -> None:
        self.settings = settings
        self._upstox_feed = upstox_feed
        self._groww_exec = groww_exec
        self._supabase = supabase_client
        self._on_status_notify = on_status_notify
        self._pipeline = pipeline
        self._scheduler = AsyncIOScheduler(timezone="Asia/Kolkata")
        self._market_session_active: bool = False
        self._recovery_task: asyncio.Task[None] | None = None
        self._screened_symbol_map: dict[str, str] = {}

    @property
    def is_running(self) -> bool:
        """Whether APScheduler is currently running."""
        return bool(self._scheduler.running)

    @property
    def market_session_active(self) -> bool:
        """Whether the intraday market session feed is currently active."""
        return self._market_session_active

    @property
    def screened_keys_count(self) -> int:
        """Number of screened active instrument keys selected for the session."""
        return len(self._screened_symbol_map)

    def _get_supabase(self) -> Client:
        return self._supabase if self._supabase is not None else get_supabase()

    async def _notify(self, message: str) -> None:
        if self._on_status_notify is None:
            return
        try:
            await self._on_status_notify(message)
        except Exception as exc:
            logger.warning("Status notification callback failed: %s", exc)

    async def _load_watchlist_key_map(self) -> dict[str, str]:
        """Return ``{SYMBOL: upstox_key}`` mapping from active/all watchlist rows."""
        try:
            sb = self._get_supabase()
            res = await asyncio.to_thread(
                lambda: sb.table("watchlist")
                .select("symbol, upstox_key")
                .execute()
            )
            mapping: dict[str, str] = {}
            for row in res.data or []:
                if isinstance(row, dict) and row.get("symbol") and row.get("upstox_key"):
                    mapping[str(row["symbol"]).strip().upper()] = str(
                        row["upstox_key"]
                    ).strip()
            return mapping
        except Exception as exc:
            logger.debug("Failed to load watchlist key map: %s", exc)
            return {}

    async def get_active_watchlist_count(self) -> int:
        """Return count of active rows in Supabase `watchlist`."""
        try:
            sb = self._get_supabase()
            res = await asyncio.to_thread(
                lambda: sb.table("watchlist")
                .select("id", count="exact")
                .eq("is_active", True)
                .execute()
            )
            if getattr(res, "count", None) is not None:
                return int(res.count)
            return len(res.data or [])
        except Exception as exc:
            logger.warning("Failed to count active watchlist rows: %s", exc)
            return 0

    def _prune_stage2_candidates(
        self,
        stage1_map: dict[str, str],
        stage1_scores: dict[str, float],
        stats_map: dict[str, Any],
        max_active_keys: int,
    ) -> dict[str, str]:
        """Apply Stage-2 Rulebook liquidity, ADR, and price pruning and cap to ``max_active_keys``."""
        min_avg_daily_volume = int(
            getattr(self.settings, "min_avg_daily_volume", 500_000)
        )
        min_stock_price = float(getattr(self.settings, "min_stock_price", 100.0))
        max_stock_price = float(getattr(self.settings, "max_stock_price", 1850.0))

        survivors: list[tuple[float, str, str]] = []
        for key, sym in stage1_map.items():
            stats = stats_map.get(key)
            adr_pct = 0.0
            if stats is not None:
                avg_vol = float(getattr(stats, "avg_daily_volume_20", 0) or 0)
                if avg_vol > 0 and avg_vol < min_avg_daily_volume:
                    continue
                adr_pct = float(getattr(stats, "adr_pct", 0.0) or 0.0)
                if adr_pct > 0 and (adr_pct < 1.0 or adr_pct > 8.0):
                    continue
                ltp = float(getattr(stats, "ltp", 0.0) or 0.0)
                if ltp > 0 and not (min_stock_price <= ltp <= max_stock_price):
                    continue
            combined_rank = stage1_scores.get(key, 0.0) + adr_pct
            survivors.append((combined_rank, key, sym))

        survivors.sort(key=lambda item: item[0], reverse=True)
        return {key: sym for _, key, sym in survivors[:max_active_keys]}

    async def run_two_stage_screener(self) -> dict[str, Any]:
        """Run Stage 1 pre-market in-play screen and Stage 2 historical Rulebook pruning."""
        sb = self._get_supabase()
        wl_res = await asyncio.to_thread(
            lambda: sb.table("watchlist")
            .select("*")
            .eq("is_active", True)
            .execute()
        )
        rows = [r for r in (wl_res.data or []) if isinstance(r, dict)]

        screener_enabled = bool(getattr(self.settings, "screener_enabled", True))
        max_active_keys = max(
            1, int(getattr(self.settings, "screener_max_active_keys", 80))
        )

        if screener_enabled:
            stage1 = await self._upstox_feed.screen_stocks_in_play(
                rows,
                max_candidates=max_active_keys * 2,
            )
        else:
            stage1 = [
                row
                for row in rows
                if row.get("upstox_key")
                and row.get("symbol")
                and row.get("is_active", True)
                and not row.get("is_frozen", False)
                and not row.get("is_asm_gsm", False)
                and row.get("is_nifty_200", True)
            ][:max_active_keys]

        stage1_map: dict[str, str] = {}
        stage1_scores: dict[str, float] = {}
        for item in stage1 or []:
            if not isinstance(item, dict) or not item.get("upstox_key"):
                continue
            key = str(item["upstox_key"]).strip()
            sym = str(item.get("symbol") or "").strip()
            if not key or not sym:
                continue
            stage1_map[key] = sym
            try:
                stage1_scores[key] = float(item.get("score") or 0.0)
            except (TypeError, ValueError):
                stage1_scores[key] = 0.0

        upstox_token = str(
            getattr(self.settings, "upstox_analytics_token", "") or ""
        ).strip()
        refreshed = (
            await self._upstox_feed.refresh_daily_stats(stage1_map)
            if (stage1_map or upstox_token)
            else {}
        ) or {}

        self._screened_symbol_map = self._prune_stage2_candidates(
            stage1_map, stage1_scores, refreshed, max_active_keys
        )
        return {
            "universe_count": len(rows),
            "stage1_count": len(stage1_map),
            "finalist_count": len(self._screened_symbol_map),
            "top_symbols": list(self._screened_symbol_map.values())[:15],
        }

    async def _auto_unfreeze_expired_corp_actions(self, today_ist: date) -> int:
        """Safely unfreeze temporary CORP_ACTION_FREEZE rows older than 5 trading or 7 calendar days."""
        sb = self._get_supabase()
        res = await asyncio.to_thread(
            lambda: sb.table("watchlist")
            .select("id, symbol, is_frozen, is_asm_gsm, freeze_reason, updated_at")
            .eq("is_frozen", True)
            .execute()
        )
        unfrozen = 0
        for row in res.data or []:
            if not isinstance(row, dict) or not row.get("is_frozen", False):
                continue
            if row.get("is_asm_gsm", False):
                continue
            reason = str(row.get("freeze_reason") or "").strip().upper()
            if "CORP_ACTION_FREEZE" not in reason:
                continue
            updated_dt = _parse_dt_utc(row.get("updated_at"))
            if updated_dt is None:
                continue
            updated_date_ist = updated_dt.astimezone(IST).date()
            trading_days = _count_trading_days_held(updated_date_ist, today_ist)
            calendar_days = (today_ist - updated_date_ist).days
            if trading_days < 5 and calendar_days < 7:
                continue

            row_id = row.get("id")
            symbol = str(row.get("symbol") or "").strip()
            if row_id:
                await asyncio.to_thread(
                    lambda rid=row_id: sb.table("watchlist")
                    .update({"is_frozen": False, "freeze_reason": None})
                    .eq("id", rid)
                    .execute()
                )
            elif symbol:
                await asyncio.to_thread(
                    lambda sym=symbol: sb.table("watchlist")
                    .update({"is_frozen": False, "freeze_reason": None})
                    .eq("symbol", sym)
                    .execute()
                )
            else:
                continue
            unfrozen += 1
            logger.info(
                "Auto-unfroze expired CORP_ACTION_FREEZE for %s (trading_days=%d, calendar_days=%d).",
                symbol or row_id,
                trading_days,
                calendar_days,
            )
        return unfrozen

    async def _ensure_breadth_daily_candles(self) -> None:
        """Ensure daily candles are cached across active Nifty 200 rows for regime breadth."""
        upstox_token = str(
            getattr(self.settings, "upstox_analytics_token", "") or ""
        ).strip()
        if not upstox_token:
            return
        if not hasattr(self._upstox_feed, "refresh_daily_stats"):
            return

        cached_map = (
            self._upstox_feed.get_daily_candles_map()
            if hasattr(self._upstox_feed, "get_daily_candles_map")
            else {}
        )
        rows = await self._fetch_active_screenable_rows()
        missing_map = {
            str(r["upstox_key"]).strip(): str(r["symbol"]).strip()
            for r in rows
            if str(r["upstox_key"]).strip() not in cached_map
        }
        if missing_map:
            await self._upstox_feed.refresh_daily_stats(missing_map)
            logger.info(
                "Cached daily candles for %d additional Nifty 200 breadth stocks.",
                len(missing_map),
            )

    async def pre_market_prep(self, *, is_recovery: bool = False) -> None:
        """08:45 IST job: holiday guard, daily reset, ISIN sync, daily stats, reconciliation, variance check."""
        today_ist = now_ist().date()
        is_trading, reason = is_nse_trading_day(today_ist)
        if not is_trading:
            logger.info("Pre-market prep skipped (%s: %s).", today_ist.isoformat(), reason)
            return

        logger.info("Running pre-market prep for %s...", today_ist.isoformat())

        state = await self._groww_exec.get_system_state()
        already_reset_today = is_recovery and state.last_trading_date == today_ist
        if already_reset_today:
            logger.info(
                "Same-day recovery (%s): preserving daily counters and trading_mode=%s.",
                today_ist.isoformat(),
                state.trading_mode,
            )
        else:
            state_reset_updates: dict[str, Any] = {
                "daily_realized_pnl": 0.0,
                "consecutive_losses": 0,
                "daily_swing_entries": 0,
                "daily_intraday_entries": 0,
                "last_trading_date": today_ist.isoformat(),
            }
            if state.trading_mode == "LOCKED_DAILY":
                state_reset_updates["trading_mode"] = "ACTIVE"
            state = await self._groww_exec.update_system_state(state_reset_updates)

        try:
            active_count = await self.get_active_watchlist_count()
            auto_seed = bool(getattr(self.settings, "auto_seed_nifty200_if_empty", True))
            upstox_token = str(
                getattr(self.settings, "upstox_analytics_token", "") or ""
            ).strip()
            if active_count == 0 and auto_seed and upstox_token:
                sb = self._get_supabase()
                seed_res = await seed_nifty200_watchlist(supabase_client=sb)
                logger.info("Auto-seeded Nifty 200 watchlist: %s", seed_res)
        except Exception as exc:
            logger.exception("Pre-market Nifty 200 auto-seed failed: %s", exc)

        try:
            unfrozen = await self._auto_unfreeze_expired_corp_actions(today_ist)
            if unfrozen:
                logger.info("Pre-market auto-unfroze %d expired CORP_ACTION_FREEZE rows.", unfrozen)
        except Exception as exc:
            logger.exception("Pre-market CORP_ACTION_FREEZE auto-unfreeze failed: %s", exc)

        try:
            sb = self._get_supabase()
            counts = await sync_watchlist_symbols(supabase_client=sb)
            logger.info("Pre-market symbol sync result: %s", counts)
        except Exception as exc:
            logger.exception("Pre-market symbol sync failed: %s", exc)

        try:
            ok = await self._groww_exec.refresh_session()
            logger.info("Pre-market Groww session refresh: authenticated=%s", ok)
        except Exception as exc:
            logger.exception("Pre-market Groww refresh failed: %s", exc)

        try:
            screener_summary = await self.run_two_stage_screener()
            logger.info("Pre-market two-stage screener result: %s", screener_summary)
        except Exception as exc:
            logger.exception("Pre-market two-stage screener failed: %s", exc)

        try:
            await self._ensure_breadth_daily_candles()
        except Exception as exc:
            logger.exception("Pre-market breadth daily candle cache failed: %s", exc)

        try:
            reconcile_res = await self._groww_exec.reconcile_with_groww()
            logger.info("Pre-market Groww reconciliation: %s", reconcile_res)
        except Exception as exc:
            logger.exception("Pre-market Groww reconciliation failed: %s", exc)

        try:
            current_equity = await self._groww_exec.get_account_equity()
            last_close = float(state.last_close_equity)
            threshold_pct = float(
                getattr(self.settings, "equity_variance_pause_pct", 2.0)
            )
            if last_close > 0 and state.trading_mode == "ACTIVE":
                variance_pct = abs(current_equity - last_close) / last_close * 100.0
                if variance_pct > threshold_pct:
                    pause_reason = (
                        f"Unexplained equity variance {variance_pct:.2f}% (> {threshold_pct:.1f}%): "
                        f"current=INR {current_equity:.2f}, last_close=INR {last_close:.2f}"
                    )
                    await self._groww_exec.update_system_state(
                        {
                            "trading_mode": "PAUSED",
                            "paused_reason": pause_reason,
                        }
                    )
                    logger.warning("Deposit/Withdrawal detector triggered: %s", pause_reason)
                    await self._notify(f"⚠️ SYSTEM PAUSED (Deposit/Withdrawal Check): {pause_reason}")
        except Exception as exc:
            logger.exception("Pre-market equity variance check failed: %s", exc)

    async def _fetch_active_screenable_rows(self) -> list[dict[str, Any]]:
        """Return active, unfrozen, non-ASM/GSM Nifty 200 rows from Supabase ``watchlist``."""
        sb = self._get_supabase()
        res = await asyncio.to_thread(
            lambda: sb.table("watchlist")
            .select("*")
            .eq("is_active", True)
            .execute()
        )
        return [
            row
            for row in (res.data or [])
            if isinstance(row, dict)
            and row.get("upstox_key")
            and row.get("symbol")
            and not row.get("is_frozen", False)
            and not row.get("is_asm_gsm", False)
            and row.get("is_nifty_200", True)
        ]

    async def _fetch_active_unfrozen_keys(self) -> list[str]:
        """Return ordered active, unfrozen ``upstox_key`` values from Supabase ``watchlist``."""
        sb = self._get_supabase()
        res = await asyncio.to_thread(
            lambda: sb.table("watchlist")
            .select("upstox_key, is_frozen")
            .eq("is_active", True)
            .execute()
        )
        return [
            str(row["upstox_key"]).strip()
            for row in (res.data or [])
            if isinstance(row, dict)
            and row.get("upstox_key")
            and not row.get("is_frozen", False)
        ]

    def _evaluate_cached_regime(self) -> RegimeAssessment | None:
        """Evaluate 4-tier market regime from cached Upstox feed data (0 API calls)."""
        try:
            if hasattr(self._upstox_feed, "get_nifty_ema_levels"):
                nifty_close, ema_20, ema_50, ema_200 = (
                    self._upstox_feed.get_nifty_ema_levels()
                )
            else:
                nifty_close, ema_20, ema_50, ema_200 = (0.0, 0.0, 0.0, 0.0)

            india_vix = (
                self._upstox_feed.get_india_vix()
                if hasattr(self._upstox_feed, "get_india_vix")
                else None
            )
            daily_map = (
                self._upstox_feed.get_daily_candles_map()
                if hasattr(self._upstox_feed, "get_daily_candles_map")
                else {}
            )
            breadth_50, breadth_200 = compute_smoothed_breadth(daily_map)
            return evaluate_market_regime(
                nifty_close=float(nifty_close),
                nifty_ema_20=float(ema_20),
                nifty_ema_50=float(ema_50),
                nifty_ema_200=float(ema_200),
                india_vix=india_vix,
                breadth_50dma_pct=breadth_50,
                breadth_200dma_pct=breadth_200,
            )
        except Exception as exc:
            logger.warning("Market regime evaluation failed: %s", exc)
            return None

    async def pre_open_scan(self) -> None:
        """09:12 IST job: re-rank active Nifty 200 universe on live pre-open gaps and evaluate regime."""
        today_ist = now_ist().date()
        is_trading, reason = is_nse_trading_day(today_ist)
        if not is_trading:
            logger.info("Pre-open scan skipped (%s: %s).", today_ist.isoformat(), reason)
            return

        max_active_keys = max(
            1, int(getattr(self.settings, "screener_max_active_keys", 80))
        )
        rows: list[dict[str, Any]] = []
        try:
            rows = await self._fetch_active_screenable_rows()
        except Exception as exc:
            logger.exception("Failed fetching active watchlist in pre_open_scan: %s", exc)

        if not rows and self._screened_symbol_map:
            rows = [
                {
                    "upstox_key": key,
                    "symbol": sym,
                    "is_active": True,
                    "is_frozen": False,
                    "is_asm_gsm": False,
                    "is_nifty_200": True,
                }
                for key, sym in self._screened_symbol_map.items()
            ]

        screener_enabled = bool(getattr(self.settings, "screener_enabled", True))
        if (
            rows
            and screener_enabled
            and hasattr(self._upstox_feed, "screen_stocks_in_play")
        ):
            try:
                reranked = await self._upstox_feed.screen_stocks_in_play(
                    rows, max_candidates=max_active_keys * 2
                )
                stage1_map: dict[str, str] = {}
                stage1_scores: dict[str, float] = {}
                for item in reranked or []:
                    if not isinstance(item, dict) or not item.get("upstox_key"):
                        continue
                    key = str(item["upstox_key"]).strip()
                    sym = str(item.get("symbol") or "").strip()
                    if not key or not sym:
                        continue
                    stage1_map[key] = sym
                    try:
                        stage1_scores[key] = float(item.get("score") or 0.0)
                    except (TypeError, ValueError):
                        stage1_scores[key] = 0.0

                stats_map: dict[str, Any] = {}
                missing_map: dict[str, str] = {}
                for key, sym in stage1_map.items():
                    cached_stat = (
                        self._upstox_feed.get_daily_stats(key)
                        if hasattr(self._upstox_feed, "get_daily_stats")
                        else None
                    )
                    if cached_stat is not None:
                        stats_map[key] = cached_stat
                    else:
                        missing_map[key] = sym

                if missing_map and hasattr(self._upstox_feed, "refresh_daily_stats"):
                    refreshed = (
                        await self._upstox_feed.refresh_daily_stats(missing_map)
                    ) or {}
                    stats_map.update(refreshed)

                refreshed_map = self._prune_stage2_candidates(
                    stage1_map, stage1_scores, stats_map, max_active_keys
                )
                if refreshed_map:
                    self._screened_symbol_map = refreshed_map
            except Exception as exc:
                logger.exception("Pre-open universe re-screening failed: %s", exc)
        elif rows and not self._screened_symbol_map:
            self._screened_symbol_map = {
                str(r["upstox_key"]).strip(): str(r["symbol"]).strip()
                for r in rows[:max_active_keys]
            }

        if self._screened_symbol_map and hasattr(self._upstox_feed, "refresh_daily_stats"):
            missing_map = {
                key: sym
                for key, sym in self._screened_symbol_map.items()
                if not (
                    hasattr(self._upstox_feed, "get_daily_stats")
                    and self._upstox_feed.get_daily_stats(key) is not None
                )
            }
            if missing_map:
                try:
                    await self._upstox_feed.refresh_daily_stats(missing_map)
                except Exception as exc:
                    logger.warning(
                        "Failed refreshing daily stats for newly screened keys: %s",
                        exc,
                    )

        keys = list(self._screened_symbol_map.keys())[:max_active_keys]
        if not keys and rows:
            keys = [str(r["upstox_key"]).strip() for r in rows[:max_active_keys]]

        gaps: dict[str, dict[str, float]] = {}
        if keys and hasattr(self._upstox_feed, "fetch_preopen_gaps"):
            try:
                gaps = await self._upstox_feed.fetch_preopen_gaps(keys)
            except Exception as exc:
                logger.exception("Pre-open gap fetch failed: %s", exc)

        gap_candidates = [
            f"{self._screened_symbol_map.get(k, k)} ({float(v.get('gap_pct', 0.0)):+.2f}%)"
            for k, v in gaps.items()
            if 1.5 <= abs(float(v.get("gap_pct", 0.0))) <= 5.0
        ]
        logger.info(
            "Pre-open scan (09:12 IST): universe=%d, screened=%d, gaps_captured=%d, 1.5%%-5.0%% gaps=%d %s",
            len(rows),
            len(self._screened_symbol_map),
            len(gaps),
            len(gap_candidates),
            gap_candidates[:10],
        )

        assessment = self._evaluate_cached_regime()
        if assessment is not None:
            vix_str = (
                f"{assessment.india_vix:.2f}"
                if assessment.india_vix is not None
                else "n/a"
            )
            b50_str = (
                f"{assessment.breadth_50dma_pct:.1f}%"
                if assessment.breadth_50dma_pct is not None
                else "n/a"
            )
            logger.info(
                "Pre-open Regime: Regime %d (%s) | size_throttle=%.2f | allowed=%s | VIX=%s | breadth_50dma=%s | reasons=%s",
                assessment.regime,
                assessment.label,
                assessment.size_throttle,
                ",".join(assessment.allowed_modes),
                vix_str,
                b50_str,
                assessment.reasons,
            )
            if assessment.regime == 4:
                reasons_text = "; ".join(assessment.reasons) or "Deep Risk-Off conditions"
                await self._notify(
                    f"🛑 Regime 4 Active (Cash Preservation | 0% Size): {reasons_text}"
                )

    async def market_open(self) -> None:
        """09:15 IST job: subscribe Upstox WebSocket v3 if trading day and not PAUSED."""
        today_ist = now_ist().date()
        is_trading, reason = is_nse_trading_day(today_ist)
        if not is_trading:
            logger.info("Market open skipped (%s: %s).", today_ist.isoformat(), reason)
            return

        state = await self._groww_exec.get_system_state()
        if state.trading_mode == "PAUSED":
            logger.warning(
                "Market open skipped: system_state is PAUSED (%s).",
                state.paused_reason or "no reason specified",
            )
            return

        logger.info("Starting market session (09:15 IST)...")
        max_active_keys = max(
            1, int(getattr(self.settings, "screener_max_active_keys", 80))
        )
        keys: list[str] = []
        if self._screened_symbol_map:
            screened_keys = list(self._screened_symbol_map.keys())[:max_active_keys]
            try:
                active_set = set(await self._fetch_active_unfrozen_keys())
                keys = (
                    [k for k in screened_keys if k in active_set]
                    if active_set
                    else screened_keys
                )
            except Exception as exc:
                logger.warning(
                    "Watchlist active check failed at market open; using screened keys: %s",
                    exc,
                )
                keys = screened_keys
        else:
            try:
                keys = (await self._fetch_active_unfrozen_keys())[:max_active_keys]
            except Exception as exc:
                logger.exception("Failed to fetch watchlist upstox_keys at market open: %s", exc)

        await self._upstox_feed.start(keys)
        upstox_token = str(
            getattr(self.settings, "upstox_analytics_token", "") or ""
        ).strip()
        if (
            upstox_token
            and keys
            and hasattr(self._upstox_feed, "warm_prior_session_1m_candles")
            and any(
                len(self._upstox_feed.get_candles(k, "1m", 25)) < 21
                for k in keys[:max_active_keys]
            )
        ):
            try:
                warmed = await self._upstox_feed.warm_prior_session_1m_candles(
                    keys[:max_active_keys], count=30
                )
                logger.info(
                    "Market open prior-session 1m warmup completed for %d/%d keys.",
                    warmed,
                    len(keys[:max_active_keys]),
                )
            except Exception as exc:
                logger.warning("Prior-session 1m warmup failed at market open: %s", exc)
        self._market_session_active = True
        logger.info("Market session active with %d watchlist keys.", len(keys))

    async def _scheduled_monitor_open_positions(self) -> None:
        current_ist = now_ist()
        is_trading, _ = is_nse_trading_day(current_ist.date())
        if not is_trading:
            return
        if not (time(9, 25) <= current_ist.time() <= time(15, 25)):
            return
        await self.monitor_open_positions()

    async def monitor_open_positions(self) -> None:
        """1-min position monitor: Paper SL/Target, Breakeven Lock, and 90m Intraday Time Stop."""
        try:
            sb = self._get_supabase()
            res = await asyncio.to_thread(
                lambda: sb.table("executed_trades")
                .select("*")
                .eq("status", "OPEN")
                .execute()
            )
            open_trades = list(res.data or [])
        except Exception as exc:
            logger.warning("Failed to fetch open trades for monitoring: %s", exc)
            return

        if not open_trades:
            return

        key_map = await self._load_watchlist_key_map()
        paper_mode = bool(getattr(self.settings, "paper_trading", True))

        for trade in open_trades:
            if not isinstance(trade, dict):
                continue
            symbol = str(trade.get("symbol") or "").strip().upper()
            upstox_key = str(trade.get("upstox_key") or "").strip() or key_map.get(symbol, "")
            if not upstox_key:
                continue

            try:
                ltp = float(await self._upstox_feed.get_ltp(upstox_key))
            except Exception as exc:
                logger.debug("Skipping monitor tick for %s (LTP unavailable): %s", symbol, exc)
                continue

            side = str(trade.get("side") or "BUY").upper()
            trade_type = str(trade.get("trade_type") or "INTRADAY").upper()
            entry_price = float(trade.get("entry_price") or 0.0)
            stop_loss = float(trade.get("stop_loss") or 0.0)
            initial_sl = float(trade.get("initial_stop_loss") or stop_loss)
            target_price = float(trade.get("target_price") or 0.0)
            breakeven_locked = bool(trade.get("breakeven_locked", False))
            is_paper = paper_mode and bool(trade.get("is_paper_trade", True))

            if entry_price <= 0:
                continue

            # 1. Paper mode SL / Target simulation
            if is_paper:
                sl_hit = (
                    (side == "BUY" and stop_loss > 0 and ltp <= stop_loss)
                    or (side == "SELL" and stop_loss > 0 and ltp >= stop_loss)
                )
                target_hit = (
                    (side == "BUY" and target_price > 0 and ltp >= target_price)
                    or (side == "SELL" and target_price > 0 and ltp <= target_price)
                )
                if sl_hit or target_hit:
                    reason = "SL_HIT" if sl_hit else "TARGET_HIT"
                    result = await self._groww_exec.exit_position(trade, ltp, reason)
                    await self._notify(
                        f"Paper Exit ({reason}): {symbol} @ INR {ltp:.2f} | PnL: INR {result['pnl']:.2f}"
                    )
                    continue

            profit_per_share = (
                (ltp - entry_price) if side == "BUY" else (entry_price - ltp)
            )
            risk_per_share = abs(entry_price - initial_sl)
            r_multiple = (
                (profit_per_share / risk_per_share) if risk_per_share > 0 else 0.0
            )
            gain_pct = (profit_per_share / entry_price) * 100.0

            # 2. Breakeven Lock (+1.5R Intraday or +6.0% Swing)
            if not breakeven_locked and (
                (trade_type == "INTRADAY" and r_multiple >= 1.5)
                or (trade_type == "SWING" and gain_pct >= 6.0)
            ):
                locked = await self._groww_exec.lock_breakeven_stop(trade)
                if locked:
                    await self._notify(
                        f"🔒 Breakeven Locked: {symbol} ({trade_type}) at LTP INR {ltp:.2f}"
                    )

            # 3. 90-min Intraday Time Stop (flat/underperforming < 0.5R after 90 min)
            if trade_type == "INTRADAY":
                executed_dt = _parse_dt_utc(trade.get("executed_at"))
                if executed_dt is not None:
                    elapsed_min = (now_utc() - executed_dt).total_seconds() / 60.0
                    if elapsed_min >= 90.0 and r_multiple < 0.5:
                        result = await self._groww_exec.exit_position(
                            trade, ltp, "TIME_STOP_90M"
                        )
                        await self._notify(
                            f"⏱️ 90m Time Stop Exit: {symbol} @ INR {ltp:.2f} | PnL: INR {result['pnl']:.2f}"
                        )

    async def _scheduled_mis_auto_square_off(self) -> None:
        is_trading, _ = is_nse_trading_day(now_ist().date())
        if not is_trading:
            return
        await self.mis_auto_square_off()

    async def mis_auto_square_off(self) -> None:
        """15:05 IST job: force-exit all open INTRADAY (MIS) positions."""
        logger.info("Running 15:05 IST MIS auto square-off check...")
        try:
            sb = self._get_supabase()
            res = await asyncio.to_thread(
                lambda: sb.table("executed_trades")
                .select("*")
                .eq("status", "OPEN")
                .execute()
            )
            open_trades = list(res.data or [])
        except Exception as exc:
            logger.exception("Failed fetching open trades for 15:05 square-off: %s", exc)
            return

        mis_trades = [
            t
            for t in open_trades
            if isinstance(t, dict)
            and (
                str(t.get("trade_type") or "").upper() == "INTRADAY"
                or str(t.get("product_type") or "").upper() == "MIS"
            )
        ]
        if not mis_trades:
            return

        key_map = await self._load_watchlist_key_map()
        for trade in mis_trades:
            symbol = str(trade.get("symbol") or "").strip().upper()
            upstox_key = str(trade.get("upstox_key") or "").strip() or key_map.get(symbol, "")
            exit_price = float(trade.get("entry_price") or 0.0)
            if upstox_key:
                try:
                    exit_price = float(await self._upstox_feed.get_ltp(upstox_key))
                except Exception as exc:
                    logger.warning(
                        "LTP fallback to entry_price for 15:05 square-off of %s: %s",
                        symbol,
                        exc,
                    )

            try:
                result = await self._groww_exec.exit_position(
                    trade, exit_price, "EOD_1505_AUTO_SQUAREOFF"
                )
                await self._notify(
                    f"🔔 15:05 MIS Auto Square-Off: {symbol} @ INR {exit_price:.2f} | PnL: INR {result['pnl']:.2f}"
                )
            except Exception as exc:
                logger.exception("Failed 15:05 auto square-off for %s: %s", symbol, exc)

    async def _scheduled_market_close(self) -> None:
        is_trading, reason = is_nse_trading_day(now_ist().date())
        if not is_trading:
            logger.info("Market close skipped (%s).", reason)
            return
        await self.market_close()

    async def market_close(self) -> None:
        """15:30 IST job: stop WS, expire proposals, 10-day Swing time stops, snapshot equity, EOD summary."""
        logger.info("Closing market session (15:30 IST)...")
        await self._upstox_feed.stop()
        self._market_session_active = False

        expired_count = 0
        total_pnl = 0.0
        trade_count = 0
        today_ist = now_ist().date()

        try:
            sb = self._get_supabase()
            expire_res = await asyncio.to_thread(
                lambda: sb.table("trade_proposals")
                .update(
                    {
                        "status": "EXPIRED",
                        "decided_via": "SCHEDULER",
                        "decided_at": now_utc().isoformat(),
                    }
                )
                .eq("status", "PENDING_APPROVAL")
                .execute()
            )
            expired_count = len(expire_res.data or [])
        except Exception as exc:
            logger.exception("Failed to expire pending trade proposals at EOD: %s", exc)

        # Check 10-trading-day Swing time stops (< +3% gain)
        try:
            sb = self._get_supabase()
            swing_res = await asyncio.to_thread(
                lambda: sb.table("executed_trades")
                .select("*")
                .eq("status", "OPEN")
                .eq("trade_type", "SWING")
                .execute()
            )
            open_swings = list(swing_res.data or [])
            if open_swings:
                key_map = await self._load_watchlist_key_map()
                for trade in open_swings:
                    if not isinstance(trade, dict):
                        continue
                    executed_dt = _parse_dt_utc(trade.get("executed_at"))
                    if executed_dt is None:
                        continue
                    entry_date_ist = executed_dt.astimezone(IST).date()
                    if _count_trading_days_held(entry_date_ist, today_ist) < 10:
                        continue

                    symbol = str(trade.get("symbol") or "").strip().upper()
                    upstox_key = str(trade.get("upstox_key") or "").strip() or key_map.get(
                        symbol, ""
                    )
                    entry_price = float(trade.get("entry_price") or 0.0)
                    if entry_price <= 0:
                        continue
                    ltp = entry_price
                    if upstox_key:
                        try:
                            ltp = float(await self._upstox_feed.get_ltp(upstox_key))
                        except Exception as exc:
                            logger.warning(
                                "LTP fallback for 10D swing time stop on %s: %s",
                                symbol,
                                exc,
                            )

                    side = str(trade.get("side") or "BUY").upper()
                    gain_pct = (
                        ((ltp - entry_price) / entry_price) * 100.0
                        if side == "BUY"
                        else ((entry_price - ltp) / entry_price) * 100.0
                    )
                    if gain_pct < 3.0:
                        res = await self._groww_exec.exit_position(
                            trade, ltp, "SWING_10D_TIME_STOP"
                        )
                        await self._notify(
                            f"📅 10-Day Swing Time Stop: {symbol} ({gain_pct:.2f}%) @ INR {ltp:.2f} | PnL: INR {res['pnl']:.2f}"
                        )
        except Exception as exc:
            logger.exception("Failed checking 10-day swing time stops at EOD: %s", exc)

        # Snapshot equity to system_state
        equity = 0.0
        try:
            equity = await self._groww_exec.get_account_equity()
            state = await self._groww_exec.get_system_state()
            new_peak = round(max(state.peak_equity, equity), 2)
            await self._groww_exec.update_system_state(
                {
                    "last_close_equity": round(equity, 2),
                    "peak_equity": new_peak,
                    "last_trading_date": today_ist.isoformat(),
                }
            )
        except Exception as exc:
            logger.exception("Failed saving EOD equity snapshot to system_state: %s", exc)

        try:
            sb = self._get_supabase()
            today_start_utc = (
                now_ist()
                .replace(hour=0, minute=0, second=0, microsecond=0)
                .astimezone(timezone.utc)
                .isoformat()
            )
            trades_res = await asyncio.to_thread(
                lambda: sb.table("executed_trades")
                .select("pnl, status, is_paper_trade")
                .gte("executed_at", today_start_utc)
                .execute()
            )
            trades = list(trades_res.data or [])
            trade_count = len(trades)
            total_pnl = sum(float(t.get("pnl") or 0.0) for t in trades)
        except Exception as exc:
            logger.exception("Failed to summarize daily executed trades at EOD: %s", exc)

        assessment = self._evaluate_cached_regime()
        if assessment is not None:
            b50_str = (
                f"{assessment.breadth_50dma_pct:.1f}%"
                if assessment.breadth_50dma_pct is not None
                else "n/a"
            )
            b200_str = (
                f"{assessment.breadth_200dma_pct:.1f}%"
                if assessment.breadth_200dma_pct is not None
                else "n/a"
            )
            vix_str = (
                f"{assessment.india_vix:.2f}"
                if assessment.india_vix is not None
                else "n/a"
            )
            logger.info(
                "EOD Market Regime & Breadth: Regime %d (%s) | size_throttle=%.2f | VIX=%s | breadth_50dma=%s | breadth_200dma=%s",
                assessment.regime,
                assessment.label,
                assessment.size_throttle,
                vix_str,
                b50_str,
                b200_str,
            )

        gate_summary = ""
        if self._pipeline is not None:
            if hasattr(self._pipeline, "get_daily_gate_counts"):
                try:
                    raw_counts = self._pipeline.get_daily_gate_counts()
                    if isinstance(raw_counts, dict) and raw_counts:
                        formatted_counts = ", ".join(
                            f"{k}={v}" for k, v in raw_counts.items()
                        )
                        gate_summary = f", gate_counts=[{formatted_counts}]"
                except Exception as exc:
                    logger.debug("Failed reading pipeline daily gate counts: %s", exc)
            elif hasattr(self._pipeline, "get_recent_rejections"):
                try:
                    recent = self._pipeline.get_recent_rejections(limit=50)
                    today_rejections = [
                        r
                        for r in recent
                        if getattr(r, "rejected_at", None) is not None
                        and r.rejected_at.astimezone(IST).date() == today_ist
                    ]
                    if today_rejections:
                        gate_summary = f", gate3_rejections={len(today_rejections)}"
                except Exception as exc:
                    logger.debug("Failed reading recent gate3 rejections: %s", exc)

        mode = "PAPER" if getattr(self.settings, "paper_trading", True) else "LIVE"
        summary = (
            f"Market Close ({mode}): trades={trade_count}, "
            f"daily_pnl=INR {total_pnl:.2f}, equity=INR {equity:.2f}, "
            f"expired_proposals={expired_count}{gate_summary}"
        )
        logger.info(summary)
        await self._notify(summary)

    async def _recover_active_session(self) -> None:
        """Background crash/restart recovery when started during live market hours."""
        try:
            logger.info("Active market hours detected on startup; running recovery...")
            await self.pre_market_prep(is_recovery=True)
            if hasattr(self._upstox_feed, "backfill_intraday_candles"):
                backfill_keys = (
                    list(self._screened_symbol_map.keys())
                    or await self._fetch_active_unfrozen_keys()
                )
                if backfill_keys:
                    backfilled = await self._upstox_feed.backfill_intraday_candles(
                        backfill_keys,
                        count=400,
                    )
                    logger.info(
                        "Session recovery backfilled intraday candles for %d/%d keys.",
                        backfilled,
                        len(backfill_keys),
                    )
            await self.market_open()
        except asyncio.CancelledError:
            logger.info("Market session recovery task cancelled.")
            raise
        except Exception as exc:
            logger.exception("Market session recovery failed: %s", exc)

    async def start(self) -> None:
        """Register IST Mon-Fri cron jobs, start APScheduler, and recover if in session."""
        if not self._scheduler.running:
            self._scheduler.add_job(
                self.pre_market_prep,
                trigger="cron",
                day_of_week="mon-fri",
                hour=8,
                minute=45,
                id="pre_market_prep",
                replace_existing=True,
            )
            self._scheduler.add_job(
                self.pre_open_scan,
                trigger="cron",
                day_of_week="mon-fri",
                hour=9,
                minute=12,
                id="pre_open_scan",
                replace_existing=True,
            )
            self._scheduler.add_job(
                self.market_open,
                trigger="cron",
                day_of_week="mon-fri",
                hour=9,
                minute=15,
                id="market_open",
                replace_existing=True,
            )
            self._scheduler.add_job(
                self._scheduled_monitor_open_positions,
                trigger="cron",
                day_of_week="mon-fri",
                hour="9-15",
                minute="*",
                id="monitor_open_positions",
                replace_existing=True,
            )
            self._scheduler.add_job(
                self._scheduled_mis_auto_square_off,
                trigger="cron",
                day_of_week="mon-fri",
                hour=15,
                minute=5,
                id="mis_auto_square_off",
                replace_existing=True,
            )
            self._scheduler.add_job(
                self._scheduled_market_close,
                trigger="cron",
                day_of_week="mon-fri",
                hour=15,
                minute=30,
                id="market_close",
                replace_existing=True,
            )
            self._scheduler.start()
            logger.info("MarketScheduler started (Asia/Kolkata Mon-Fri jobs).")

        current_ist = now_ist()
        is_trading, _ = is_nse_trading_day(current_ist.date())
        if (
            is_trading
            and time(9, 15) <= current_ist.time() < time(15, 30)
            and (self._recovery_task is None or self._recovery_task.done())
        ):
            self._recovery_task = asyncio.create_task(
                self._recover_active_session(),
                name="market-session-recovery",
            )

    async def stop(self) -> None:
        """Cancel recovery, stop Upstox feed, and shut down APScheduler."""
        if self._recovery_task is not None and not self._recovery_task.done():
            self._recovery_task.cancel()
            try:
                await self._recovery_task
            except asyncio.CancelledError:
                pass
        self._recovery_task = None

        await self._upstox_feed.stop()
        self._market_session_active = False

        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            logger.info("MarketScheduler stopped.")
