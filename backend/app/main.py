"""FastAPI application entrypoint, approval guardrails, and lifecycle wiring."""

from __future__ import annotations

import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import timezone
from typing import Any, Literal

from fastapi import Body, Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from supabase import Client

from app.broker import GrowwExecutor, UpstoxFeedManager
from app.config import Settings, get_settings
from app.db import get_supabase, now_ist, now_utc, set_supabase_client
from app.engine import MultiAgentPipeline, QuantScanner
from app.models import (
    Candle,
    HealthResponse,
    ProposalActionRequest,
    ProposalActionResponse,
    TradeProposalRecord,
)
from app.notify import TelegramNotifier
from app.scheduler import MarketScheduler

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)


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

        upstox_feed.register_candle_callback(_on_candle_closed)
        await notifier.start(_telegram_approval_handler)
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

    @fastapi_app.get("/api/health", response_model=HealthResponse)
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

        return HealthResponse(
            status="ok" if scheduler_running else "degraded",
            paper_trading=cfg.paper_trading,
            market_session_active=market_active,
            websocket_connected=ws_connected,
            scheduler_running=scheduler_running,
            groww_authenticated=groww_auth,
            active_watchlist_count=watchlist_count,
            timestamp_ist=now_ist().isoformat(),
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

    return fastapi_app


app = create_app()
