"""FastAPI application entrypoint, approval guardrails, and lifecycle wiring."""

from __future__ import annotations

import asyncio
import html
import inspect
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import timezone
from typing import Any, Literal

from fastapi import Body, Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from supabase import Client

from app.broker import GrowwExecutor, UpstoxFeedManager, seed_nifty200_watchlist
from app.config import Settings, get_settings
from app.db import get_supabase, now_ist, now_utc, set_supabase_client
from app.engine import MultiAgentPipeline, QuantScanner, build_radar_snapshot
from app.engine.anti_loss import RiskConfig
from app.engine.regime import (
    RegimeAssessment,
    compute_smoothed_breadth,
    evaluate_market_regime,
)
from app.models import (
    Candle,
    HealthResponse,
    ProposalActionRequest,
    ProposalActionResponse,
    RadarResponse,
    SystemStateRecord,
    TradeProposalRecord,
    TradingModeStr,
)
from app.notify import TelegramNotifier
from app.scheduler import MarketScheduler

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)


class SystemPauseRequest(BaseModel):
    """Optional metadata payload for POST /api/system/pause."""

    reason: str | None = None


def _format_system_status_text(settings: Settings, state: SystemStateRecord) -> str:
    """Format trading mode, system state, PnL, and IST time for Telegram replies."""
    mode = "PAPER" if settings.paper_trading else "LIVE"
    lines = [
        "<b>Trading Agent Status</b>",
        f"<b>Mode:</b> <code>{mode}</code>",
        f"<b>Trading State:</b> <code>{html.escape(state.trading_mode)}</code>",
    ]
    if state.paused_reason:
        lines.append(f"<b>Reason:</b> {html.escape(state.paused_reason)}")
    lines.extend(
        [
            f"<b>Daily PnL:</b> <code>₹{state.daily_realized_pnl:,.2f}</code>",
            f"<b>Consecutive Losses:</b> <code>{state.consecutive_losses}</code>",
            f"<b>Time:</b> <code>{now_ist().strftime('%H:%M:%S IST (%d %b %Y)')}</code>",
        ]
    )
    return "\n".join(lines)


async def _read_system_state(groww_exec: Any, sb: Any) -> SystemStateRecord | None:
    """Fetch SystemStateRecord from GrowwExecutor or Supabase, returning None if unavailable."""
    if groww_exec is not None and hasattr(groww_exec, "get_system_state"):
        try:
            maybe_state = groww_exec.get_system_state()
            state = (
                await maybe_state
                if inspect.isawaitable(maybe_state)
                else maybe_state
            )
            if isinstance(state, SystemStateRecord):
                return state
            if isinstance(state, dict) and isinstance(state.get("trading_mode"), str):
                return SystemStateRecord(**state)
            mode = getattr(state, "trading_mode", None)
            if isinstance(mode, str):
                raw_pnl = getattr(state, "daily_realized_pnl", 0.0)
                raw_losses = getattr(state, "consecutive_losses", 0)
                raw_equity = getattr(state, "account_equity", 2000.0)
                raw_peak = getattr(state, "peak_equity", 2000.0)
                raw_reason = getattr(state, "paused_reason", None)
                return SystemStateRecord(
                    trading_mode=mode,  # type: ignore[arg-type]
                    paused_reason=raw_reason if isinstance(raw_reason, str) else None,
                    account_equity=float(raw_equity)
                    if isinstance(raw_equity, (int, float))
                    else 2000.0,
                    daily_realized_pnl=float(raw_pnl)
                    if isinstance(raw_pnl, (int, float))
                    else 0.0,
                    consecutive_losses=int(raw_losses)
                    if isinstance(raw_losses, int)
                    else 0,
                    peak_equity=float(raw_peak)
                    if isinstance(raw_peak, (int, float))
                    else 2000.0,
                )
        except Exception as exc:
            logger.debug("Could not read system_state from groww_exec: %s", exc)

    if sb is not None:
        try:
            res = await asyncio.to_thread(
                lambda: sb.table("system_state")
                .select("*")
                .eq("id", "default")
                .execute()
            )
            rows = res.data if isinstance(res.data, list) else []
            if rows and isinstance(rows[0], dict):
                return SystemStateRecord(**rows[0])
        except Exception as exc:
            logger.debug("Could not read system_state from supabase: %s", exc)

    return None


async def _fetch_proposal_row(sb: Client, proposal_id: str) -> dict[str, Any] | None:
    """Fetch a single trade_proposals row by ID."""
    res = await asyncio.to_thread(
        lambda: sb.table("trade_proposals").select("*").eq("id", proposal_id).execute()
    )
    rows = res.data or []
    return rows[0] if rows else None


async def _update_proposal_row(
    sb: Client,
    proposal_id: str,
    payload: dict[str, Any],
    expected_status: str | None = None,
) -> list[dict[str, Any]]:
    """Update a trade_proposals row, optionally guarded by expected current status."""

    def _run() -> Any:
        query = sb.table("trade_proposals").update(payload).eq("id", proposal_id)
        if expected_status is not None:
            query = query.eq("status", expected_status)
        return query.execute()

    res = await asyncio.to_thread(_run)
    return list(res.data or [])


async def _mark_proposal_failed(
    sb: Client,
    proposal_id: str,
    reason: str,
    decided_via: Literal["TELEGRAM", "DASHBOARD", "API"],
) -> None:
    """Persist FAILED status and rejection reason for an executing proposal."""
    await _update_proposal_row(
        sb,
        proposal_id,
        {
            "status": "FAILED",
            "rejection_reason": reason,
            "decided_via": decided_via,
            "decided_at": now_utc().isoformat(),
        },
    )


async def process_proposal_decision(
    app_state: Any,
    proposal_id: str,
    action: Literal["approve", "reject"],
    decided_via: Literal["TELEGRAM", "DASHBOARD", "API"] = "API",
    reason: str | None = None,
) -> ProposalActionResponse:
    """Execute atomic approval/rejection with expiry, slippage, and broker guardrails."""
    sb: Client = app_state.supabase
    settings: Settings = app_state.settings
    upstox_feed: UpstoxFeedManager = app_state.upstox_feed
    groww_exec: GrowwExecutor = app_state.groww_exec

    existing = await _fetch_proposal_row(sb, proposal_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Proposal {proposal_id} not found",
        )

    current_status = str(existing.get("status") or "")
    if current_status != "PENDING_APPROVAL":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Proposal {proposal_id} is already {current_status}",
        )

    if action == "reject":
        rejection_reason = reason or "Manual user rejection"
        updated = await _update_proposal_row(
            sb,
            proposal_id,
            {
                "status": "REJECTED",
                "decided_via": decided_via,
                "decided_at": now_utc().isoformat(),
                "rejection_reason": rejection_reason,
            },
            expected_status="PENDING_APPROVAL",
        )
        if not updated:
            latest = await _fetch_proposal_row(sb, proposal_id)
            latest_status = (latest or {}).get("status", "UNKNOWN")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Proposal {proposal_id} is already {latest_status}",
            )
        return ProposalActionResponse(
            proposal_id=proposal_id,
            status="REJECTED",
            message="Proposal rejected",
            executed_trade_id=None,
            groww_order_id=None,
            is_paper_trade=None,
            slippage_pct=None,
        )

    # 1. Atomic lock: PENDING_APPROVAL -> EXECUTING
    locked = await _update_proposal_row(
        sb,
        proposal_id,
        {"status": "EXECUTING"},
        expected_status="PENDING_APPROVAL",
    )
    if not locked:
        latest = await _fetch_proposal_row(sb, proposal_id)
        latest_status = (latest or {}).get("status", "UNKNOWN")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Proposal {proposal_id} is already {latest_status}",
        )

    proposal = TradeProposalRecord.model_validate({**existing, **locked[0]})

    # 2. Expiry check
    expires_at = (
        proposal.expires_at.replace(tzinfo=timezone.utc)
        if proposal.expires_at.tzinfo is None
        else proposal.expires_at.astimezone(timezone.utc)
    )
    if now_utc() >= expires_at:
        await _update_proposal_row(
            sb,
            proposal_id,
            {
                "status": "EXPIRED",
                "decided_via": decided_via,
                "decided_at": now_utc().isoformat(),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail=f"Proposal {proposal_id} expired at {expires_at.isoformat()}",
        )

    # 2b. System trading_mode check & Rulebook Section 2.4 no-duplicate open position guard
    system_state = await _read_system_state(groww_exec, sb)
    if system_state is not None and system_state.trading_mode != "ACTIVE":
        err_msg = f"Trading mode is {system_state.trading_mode}; cannot execute order"
        await _mark_proposal_failed(sb, proposal_id, err_msg, decided_via)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=err_msg)

    open_res = await asyncio.to_thread(
        lambda: sb.table("executed_trades")
        .select("id")
        .eq("symbol", proposal.symbol)
        .eq("status", "OPEN")
        .execute()
    )
    open_rows = open_res.data if isinstance(open_res.data, list) else []
    if open_rows:
        err_msg = f"Duplicate open position already exists for {proposal.symbol}"
        await _mark_proposal_failed(sb, proposal_id, err_msg, decided_via)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=err_msg)

    active_equity = (
        float(system_state.account_equity)
        if system_state is not None
        else float(settings.total_capital)
    )
    max_open_pos = RiskConfig.from_settings(
        settings, current_equity=active_equity
    ).max_open_positions
    all_open_res = await asyncio.to_thread(
        lambda: sb.table("executed_trades")
        .select("id")
        .eq("status", "OPEN")
        .execute()
    )
    all_open_rows = all_open_res.data if isinstance(all_open_res.data, list) else []
    if len(all_open_rows) >= max_open_pos:
        err_msg = (
            f"Max open positions ({max_open_pos}) already reached; cannot approve {proposal.symbol}"
        )
        await _mark_proposal_failed(sb, proposal_id, err_msg, decided_via)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=err_msg)

    # 3. Live slippage guard
    if not proposal.upstox_key:
        err_msg = "Proposal missing upstox_key for live LTP check"
        await _mark_proposal_failed(sb, proposal_id, err_msg, decided_via)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=err_msg)

    try:
        live_ltp = await upstox_feed.get_ltp(proposal.upstox_key)
    except Exception as exc:
        err_msg = f"Failed to fetch live LTP: {exc}"
        await _mark_proposal_failed(sb, proposal_id, err_msg, decided_via)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=err_msg)

    slippage_pct = (
        abs(live_ltp - proposal.entry_price) / proposal.entry_price * 100.0
    )
    if slippage_pct > settings.max_slippage_pct:
        err_msg = f"Slippage {slippage_pct:.2f}% exceeded limit"
        await _mark_proposal_failed(sb, proposal_id, err_msg, decided_via)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=err_msg)

    # 4. Order execution (paper or live Groww)
    try:
        result = await groww_exec.execute_order(proposal, live_ltp)
    except Exception as exc:
        err_msg = f"Order execution error: {exc}"
        await _mark_proposal_failed(sb, proposal_id, err_msg, decided_via)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=err_msg)

    if not result.success:
        await _mark_proposal_failed(sb, proposal_id, result.message, decided_via)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=result.message,
        )

    await _update_proposal_row(
        sb,
        proposal_id,
        {
            "status": "APPROVED",
            "decided_via": decided_via,
            "decided_at": now_utc().isoformat(),
        },
    )

    return ProposalActionResponse(
        proposal_id=proposal_id,
        status="APPROVED",
        message=result.message,
        executed_trade_id=result.executed_trade_id,
        groww_order_id=result.groww_order_id,
        is_paper_trade=result.is_paper_trade,
        slippage_pct=round(slippage_pct, 4),
    )


def verify_bearer_token(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> None:
    """Validate API Bearer token using constant-time comparison."""
    settings: Settings = getattr(request.app.state, "settings", None) or get_settings()
    expected = settings.api_bearer_token or ""
    if (
        creds is None
        or creds.scheme.lower() != "bearer"
        or not expected
        or not secrets.compare_digest(creds.credentials, expected)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def create_app(
    settings: Settings | None = None,
    supabase_client: Client | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        if supabase_client is not None:
            set_supabase_client(supabase_client)
            sb = supabase_client
        else:
            sb = get_supabase(
                resolved_settings.supabase_url,
                resolved_settings.supabase_service_key,
            )

        upstox_feed = UpstoxFeedManager(resolved_settings)
        groww_exec = GrowwExecutor(resolved_settings, supabase_client=sb)
        scanner = QuantScanner(resolved_settings, upstox_feed, sb)
        pipeline = MultiAgentPipeline(resolved_settings, upstox_feed, groww_exec, sb)
        notifier = TelegramNotifier(resolved_settings)
        scheduler = MarketScheduler(
            resolved_settings,
            upstox_feed,
            groww_exec,
            supabase_client=sb,
            on_status_notify=notifier.send_status_message,
            pipeline=pipeline,
        )

        app_instance.state.settings = resolved_settings
        app_instance.state.supabase = sb
        app_instance.state.upstox_feed = upstox_feed
        app_instance.state.groww_exec = groww_exec
        app_instance.state.scanner = scanner
        app_instance.state.pipeline = pipeline
        app_instance.state.notifier = notifier
        app_instance.state.scheduler = scheduler

        async def _on_candle_closed(upstox_key: str, candle: Candle) -> None:
            trigger = await scanner.on_candle_closed(upstox_key, candle)
            if trigger is None:
                return
            proposal = await pipeline.evaluate_trigger(trigger)
            if proposal is not None:
                await notifier.send_trade_proposal(proposal)
            elif hasattr(scanner, "extend_cooldown"):
                sig_params = inspect.signature(scanner.extend_cooldown).parameters
                if "reference_ts" in sig_params:
                    maybe_coro = scanner.extend_cooldown(
                        upstox_key, minutes=45, reference_ts=candle.timestamp
                    )
                else:
                    maybe_coro = scanner.extend_cooldown(upstox_key, minutes=45)
                if inspect.isawaitable(maybe_coro):
                    await maybe_coro

        async def _telegram_approval_handler(
            proposal_id: str,
            action: Literal["approve", "reject"],
            decided_via: Literal["TELEGRAM", "DASHBOARD", "API"] = "TELEGRAM",
        ) -> ProposalActionResponse:
            return await process_proposal_decision(
                app_instance.state,
                proposal_id=proposal_id,
                action=action,
                decided_via=decided_via,
            )

        async def _telegram_system_control_handler(
            command: Literal["pause", "resume", "status"],
        ) -> str:
            if command == "pause":
                sys_state = await groww_exec.update_system_state(
                    {
                        "trading_mode": "PAUSED",
                        "paused_reason": "Manual Telegram /pause",
                    }
                )
            elif command == "resume":
                sys_state = await groww_exec.update_system_state(
                    {
                        "trading_mode": "ACTIVE",
                        "paused_reason": None,
                    }
                )
            else:
                sys_state = await groww_exec.get_system_state()
            return _format_system_status_text(resolved_settings, sys_state)

        upstox_feed.register_candle_callback(_on_candle_closed)
        await notifier.start(
            _telegram_approval_handler,
            system_control_handler=_telegram_system_control_handler,
        )
        await scheduler.start()

        try:
            yield
        finally:
            await scheduler.stop()
            await notifier.stop()

    fastapi_app = FastAPI(
        title="Trading Agent API",
        version="1.0.0",
        lifespan=lifespan,
    )
    fastapi_app.state.settings = resolved_settings

    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @fastapi_app.api_route("/", methods=["GET", "HEAD"])
    async def root_status() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "trading-agent-backend",
            "health": "/api/health",
        }

    def _evaluate_health_regime(upstox_feed_mgr: Any) -> RegimeAssessment:
        """Compute 4-tier market regime from cached Upstox feed data (0 API calls)."""
        if upstox_feed_mgr is not None and hasattr(
            upstox_feed_mgr, "get_nifty_ema_levels"
        ):
            nifty_close, ema_20, ema_50, ema_200 = (
                upstox_feed_mgr.get_nifty_ema_levels()
            )
        else:
            nifty_close, ema_20, ema_50, ema_200 = (0.0, 0.0, 0.0, 0.0)

        india_vix = (
            upstox_feed_mgr.get_india_vix()
            if upstox_feed_mgr is not None and hasattr(upstox_feed_mgr, "get_india_vix")
            else None
        )
        daily_map = (
            upstox_feed_mgr.get_daily_candles_map()
            if upstox_feed_mgr is not None
            and hasattr(upstox_feed_mgr, "get_daily_candles_map")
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

    @fastapi_app.api_route(
        "/api/health",
        methods=["GET", "HEAD"],
        response_model=HealthResponse,
    )
    async def health_check(request: Request) -> HealthResponse:
        state = request.app.state
        cfg: Settings = state.settings
        scheduler: MarketScheduler | None = getattr(state, "scheduler", None)
        upstox_feed: UpstoxFeedManager | None = getattr(state, "upstox_feed", None)
        groww_exec: GrowwExecutor | None = getattr(state, "groww_exec", None)

        scheduler_running = scheduler.is_running if scheduler is not None else False
        market_active = (
            scheduler.market_session_active if scheduler is not None else False
        )
        ws_connected = upstox_feed.is_connected if upstox_feed is not None else False
        groww_auth = groww_exec.is_authenticated if groww_exec is not None else False
        watchlist_count = (
            await scheduler.get_active_watchlist_count()
            if scheduler is not None
            else 0
        )
        raw_screened_count = (
            getattr(scheduler, "screened_keys_count", 0)
            if scheduler is not None
            else 0
        )
        screened_keys_count = (
            int(raw_screened_count)
            if isinstance(raw_screened_count, int)
            and not isinstance(raw_screened_count, bool)
            else 0
        )

        trading_mode: TradingModeStr = "ACTIVE"
        daily_realized_pnl = 0.0
        consecutive_losses = 0
        peak_equity = float(cfg.total_capital)
        current_equity = float(cfg.total_capital)

        sys_state = await _read_system_state(groww_exec, getattr(state, "supabase", None))
        if sys_state is not None:
            trading_mode = sys_state.trading_mode
            daily_realized_pnl = float(sys_state.daily_realized_pnl)
            consecutive_losses = int(sys_state.consecutive_losses)
            peak_equity = float(sys_state.peak_equity)
            current_equity = float(sys_state.account_equity)

        account_tier = cfg.get_account_tier(current_equity)
        regime = _evaluate_health_regime(upstox_feed)

        return HealthResponse(
            status="ok" if scheduler_running else "degraded",
            paper_trading=cfg.paper_trading,
            trading_mode=trading_mode,
            market_session_active=market_active,
            websocket_connected=ws_connected,
            scheduler_running=scheduler_running,
            groww_authenticated=groww_auth,
            active_watchlist_count=watchlist_count,
            screened_keys_count=screened_keys_count,
            daily_realized_pnl=daily_realized_pnl,
            consecutive_losses=consecutive_losses,
            peak_equity=peak_equity,
            account_tier=account_tier,
            market_regime=regime.regime,
            regime_label=regime.label,
            size_throttle=regime.size_throttle,
            india_vix=regime.india_vix,
            timestamp_ist=now_ist().isoformat(),
        )

    @fastapi_app.get(
        "/api/radar",
        response_model=RadarResponse,
    )
    async def get_scanner_radar(request: Request) -> RadarResponse:
        state = request.app.state
        pipeline = getattr(state, "pipeline", None)
        snapshot = build_radar_snapshot(
            settings=state.settings,
            scheduler=getattr(state, "scheduler", None),
            upstox_feed=getattr(state, "upstox_feed", None),
            scanner=getattr(state, "scanner", None),
            pipeline=pipeline,
        )
        if (
            not snapshot.gate_counts
            and pipeline is not None
            and hasattr(pipeline, "get_daily_gate_counts")
        ):
            raw_counts = pipeline.get_daily_gate_counts()
            if isinstance(raw_counts, dict) and raw_counts:
                snapshot = snapshot.model_copy(
                    update={
                        "gate_counts": {str(k): int(v) for k, v in raw_counts.items()}
                    }
                )
        return snapshot

    @fastapi_app.post(
        "/api/system/pause",
        response_model=SystemStateRecord,
        dependencies=[Depends(verify_bearer_token)],
    )
    async def pause_system(
        request: Request,
        payload: SystemPauseRequest | None = Body(default=None),
    ) -> SystemStateRecord:
        groww_exec: GrowwExecutor | None = getattr(request.app.state, "groww_exec", None)
        if groww_exec is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GrowwExecutor not initialized",
            )
        paused_reason = (
            payload.reason
            if payload is not None and payload.reason
            else "Manual API pause"
        )
        return await groww_exec.update_system_state(
            {
                "trading_mode": "PAUSED",
                "paused_reason": paused_reason,
            }
        )

    @fastapi_app.post(
        "/api/system/resume",
        response_model=SystemStateRecord,
        dependencies=[Depends(verify_bearer_token)],
    )
    async def resume_system(request: Request) -> SystemStateRecord:
        groww_exec: GrowwExecutor | None = getattr(request.app.state, "groww_exec", None)
        if groww_exec is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GrowwExecutor not initialized",
            )
        return await groww_exec.update_system_state(
            {
                "trading_mode": "ACTIVE",
                "paused_reason": None,
            }
        )

    @fastapi_app.post(
        "/api/proposals/{proposal_id}/approve",
        response_model=ProposalActionResponse,
        dependencies=[Depends(verify_bearer_token)],
    )
    async def approve_proposal(
        proposal_id: str,
        request: Request,
        payload: ProposalActionRequest | None = Body(default=None),
    ) -> ProposalActionResponse:
        decided_via = payload.decided_via if payload is not None else "API"
        reason = payload.reason if payload is not None else None
        return await process_proposal_decision(
            request.app.state,
            proposal_id=proposal_id,
            action="approve",
            decided_via=decided_via,
            reason=reason,
        )

    @fastapi_app.post(
        "/api/proposals/{proposal_id}/reject",
        response_model=ProposalActionResponse,
        dependencies=[Depends(verify_bearer_token)],
    )
    async def reject_proposal(
        proposal_id: str,
        request: Request,
        payload: ProposalActionRequest | None = Body(default=None),
    ) -> ProposalActionResponse:
        decided_via = payload.decided_via if payload is not None else "API"
        reason = payload.reason if payload is not None else None
        return await process_proposal_decision(
            request.app.state,
            proposal_id=proposal_id,
            action="reject",
            decided_via=decided_via,
            reason=reason,
        )

    @fastapi_app.post(
        "/api/watchlist/sync-nifty200",
        dependencies=[Depends(verify_bearer_token)],
    )
    async def sync_nifty200_watchlist(request: Request) -> dict[str, Any]:
        sb: Client | None = getattr(request.app.state, "supabase", None)
        scanner: QuantScanner | None = getattr(request.app.state, "scanner", None)
        if sb is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Supabase client not initialized",
            )
        try:
            result = await seed_nifty200_watchlist(supabase_client=sb)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Nifty 200 watchlist sync failed: {exc}",
            ) from exc

        if scanner is not None and hasattr(scanner, "refresh_watchlist_cache"):
            maybe_coro = scanner.refresh_watchlist_cache()
            if inspect.isawaitable(maybe_coro):
                await maybe_coro

        if isinstance(result, dict):
            return {"status": "ok", **result}
        if hasattr(result, "model_dump"):
            return {"status": "ok", **result.model_dump()}
        return {"status": "ok", "result": result}

    @fastapi_app.post(
        "/api/screener/refresh",
        dependencies=[Depends(verify_bearer_token)],
    )
    async def refresh_screener(request: Request) -> dict[str, Any]:
        scheduler: MarketScheduler | None = getattr(request.app.state, "scheduler", None)
        upstox_feed: UpstoxFeedManager | None = getattr(
            request.app.state, "upstox_feed", None
        )
        if scheduler is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="MarketScheduler not initialized",
            )
        try:
            summary = await scheduler.run_two_stage_screener()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Two-stage screener refresh failed: {exc}",
            ) from exc

        feed_refreshed = False
        if (
            scheduler.market_session_active
            and scheduler._screened_symbol_map
            and upstox_feed is not None
        ):
            await upstox_feed.start(list(scheduler._screened_symbol_map.keys()))
            feed_refreshed = True

        return {
            "status": "ok",
            "feed_refreshed": feed_refreshed,
            **(summary if isinstance(summary, dict) else {"summary": summary}),
        }

    return fastapi_app


app = create_app()
