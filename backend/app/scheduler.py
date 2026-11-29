"""APScheduler daily market lifecycle orchestration (IST Mon-Fri 08:45 / 09:15 / 15:30)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import time, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from supabase import Client

from app.broker import GrowwExecutor, UpstoxFeedManager, sync_watchlist_symbols
from app.db import get_supabase, now_ist, now_utc

logger = logging.getLogger(__name__)

StatusNotifyCallback = Callable[[str], Awaitable[None]]


class MarketScheduler:
    """Manages pre-market prep, market open feed, EOD closeout, and mid-day recovery."""

    def __init__(
        self,
        settings: Any,
        upstox_feed: UpstoxFeedManager,
        groww_exec: GrowwExecutor,
        supabase_client: Client | None = None,
        on_status_notify: StatusNotifyCallback | None = None,
    ) -> None:
        self.settings = settings
        self._upstox_feed = upstox_feed
        self._groww_exec = groww_exec
        self._supabase = supabase_client
        self._on_status_notify = on_status_notify
        self._scheduler = AsyncIOScheduler(timezone="Asia/Kolkata")
        self._market_session_active: bool = False
        self._recovery_task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        """Whether APScheduler is currently running."""
        return bool(self._scheduler.running)

    @property
    def market_session_active(self) -> bool:
        """Whether the intraday market session feed is currently active."""
        return self._market_session_active

    def _get_supabase(self) -> Client:
        return self._supabase if self._supabase is not None else get_supabase()

    async def _notify(self, message: str) -> None:
        if self._on_status_notify is None:
            return
        try:
            await self._on_status_notify(message)
        except Exception as exc:
            logger.warning("Status notification callback failed: %s", exc)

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

    async def pre_market_prep(self) -> None:
        """08:45 IST job: sync Upstox/Groww symbols and refresh Groww TOTP session."""
        logger.info("Running pre-market prep (symbol sync + Groww TOTP refresh)...")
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

    async def market_open(self) -> None:
        """09:15 IST job: subscribe Upstox WebSocket v3 to active watchlist keys."""
        logger.info("Starting market session (09:15 IST)...")
        keys: list[str] = []
        try:
            sb = self._get_supabase()
            res = await asyncio.to_thread(
                lambda: sb.table("watchlist")
                .select("upstox_key")
                .eq("is_active", True)
                .execute()
            )
            keys = [
                str(row["upstox_key"]).strip()
                for row in (res.data or [])
                if isinstance(row, dict) and row.get("upstox_key")
            ]
        except Exception as exc:
            logger.exception("Failed to fetch watchlist upstox_keys at market open: %s", exc)

        await self._upstox_feed.start(keys)
        self._market_session_active = True
        logger.info("Market session active with %d watchlist keys.", len(keys))

    async def market_close(self) -> None:
        """15:30 IST job: stop WS feed, expire pending proposals, summarize daily PnL."""
        logger.info("Closing market session (15:30 IST)...")
        await self._upstox_feed.stop()
        self._market_session_active = False

        expired_count = 0
        total_pnl = 0.0
        trade_count = 0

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

        mode = "PAPER" if getattr(self.settings, "paper_trading", True) else "LIVE"
        summary = (
            f"Market Close ({mode}): trades={trade_count}, "
            f"daily_pnl=INR {total_pnl:.2f}, expired_proposals={expired_count}"
        )
        logger.info(summary)
        await self._notify(summary)

    async def _recover_active_session(self) -> None:
        """Background crash/restart recovery when started during live market hours."""
        try:
            logger.info("Active market hours detected on startup; running recovery...")
            await self.pre_market_prep()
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
                self.market_open,
                trigger="cron",
                day_of_week="mon-fri",
                hour=9,
                minute=15,
                id="market_open",
                replace_existing=True,
            )
            self._scheduler.add_job(
                self.market_close,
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
        if (
            current_ist.weekday() < 5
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
