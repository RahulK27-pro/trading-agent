"""Groww TOTP session management, margin/positions queries, and paper/live order execution."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import uuid4

import pyotp
from supabase import Client

try:
    from growwapi import GrowwAPI
except ImportError:  # pragma: no cover - optional in environments without SDK
    GrowwAPI = None  # type: ignore[assignment]

from app.db import get_supabase, now_ist
from app.models import ExecutionResult, TradeProposalRecord

logger = logging.getLogger(__name__)


def _extract_attr_or_key(obj: Any, *keys: str) -> Any:
    """Safely read the first matching key or attribute from a dict or SDK response."""
    if obj is None:
        return None
    for key in keys:
        if isinstance(obj, dict) and key in obj and obj[key] is not None:
            return obj[key]
        if hasattr(obj, key):
            val = getattr(obj, key)
            if val is not None:
                return val
    return None


def _extract_available_margin(details: Any) -> float | None:
    """Extract clear cash / available margin from Groww margin payload."""
    if isinstance(details, (int, float)):
        return float(details)
    if not isinstance(details, dict):
        return None

    top_val = _extract_attr_or_key(
        details,
        "clear_cash",
        "available_cash",
        "net_available_margin",
        "cash_available",
        "available_margin",
    )
    if top_val is not None:
        try:
            return float(top_val)
        except (TypeError, ValueError):
            pass

    for nested_key in ("equity_margin_details", "payload", "data"):
        nested = details.get(nested_key)
        if isinstance(nested, dict):
            nested_val = _extract_attr_or_key(
                nested,
                "mis_margin_available",
                "cnc_margin_available",
                "clear_cash",
                "available_cash",
                "net_available_margin",
            )
            if nested_val is not None:
                try:
                    return float(nested_val)
                except (TypeError, ValueError):
                    pass
    return None


class GrowwExecutor:
    """Handles Groww API authentication and paper/live order + OCO execution."""

    def __init__(
        self,
        settings: Any,
        supabase_client: Client | None = None,
    ) -> None:
        self.settings = settings
        self._supabase = supabase_client
        self._client: Any = None
        self._authenticated: bool = False

    @property
    def is_authenticated(self) -> bool:
        """Whether a live Groww API session is currently authenticated."""
        return self._authenticated

    def _get_supabase(self) -> Client:
        return self._supabase if self._supabase is not None else get_supabase()

    @staticmethod
    def _resolve_trading_symbol(proposal: TradeProposalRecord) -> str:
        if proposal.groww_symbol:
            if proposal.groww_symbol.startswith("NSE-"):
                return proposal.groww_symbol[4:]
            return proposal.groww_symbol
        return proposal.symbol

    async def refresh_session(self) -> bool:
        """Authenticate with Groww using API key + TOTP secret."""
        api_key = str(getattr(self.settings, "groww_api_key", "") or "").strip()
        totp_secret = str(getattr(self.settings, "groww_totp_secret", "") or "").strip()

        if not api_key or not totp_secret:
            logger.warning(
                "Groww API key or TOTP secret missing; continuing unauthenticated."
            )
            self._authenticated = False
            self._client = None
            return False

        if GrowwAPI is None:
            logger.warning("growwapi SDK not installed; cannot authenticate.")
            self._authenticated = False
            self._client = None
            return False

        try:
            totp_code = pyotp.TOTP(totp_secret).now()
            token = await asyncio.to_thread(
                GrowwAPI.get_access_token,
                api_key=api_key,
                totp=totp_code,
            )
            if not token:
                logger.warning("Groww get_access_token returned empty token.")
                self._authenticated = False
                self._client = None
                return False

            self._client = GrowwAPI(token)
            self._authenticated = True
            logger.info("Groww API session refreshed successfully.")
            return True
        except Exception as exc:
            logger.warning("Groww authentication failed: %s", exc)
            self._authenticated = False
            self._client = None
            return False

    async def get_available_margin(self) -> float:
        """Return live available cash/margin or simulated buying power in paper mode."""
        if self._authenticated and self._client is not None:
            try:
                details = await asyncio.to_thread(
                    self._client.get_available_margin_details
                )
                margin = _extract_available_margin(details)
                if margin is not None:
                    return margin
                logger.warning(
                    "Unable to parse Groww margin details payload: %s", details
                )
            except Exception as exc:
                logger.warning("Failed to fetch Groww available margin: %s", exc)

        if getattr(self.settings, "paper_trading", True):
            return float(
                self.settings.max_capital_per_trade * self.settings.max_open_positions
            )
        return 0.0

    async def get_open_positions(self) -> list[dict[str, Any]]:
        """Return currently open positions from Supabase (paper) or Groww (live)."""
        if getattr(self.settings, "paper_trading", True):
            sb = self._get_supabase()
            res = await asyncio.to_thread(
                lambda: sb.table("executed_trades")
                .select("*")
                .eq("status", "OPEN")
                .eq("is_paper_trade", True)
                .execute()
            )
            return list(res.data or [])

        if not self._authenticated or self._client is None:
            ok = await self.refresh_session()
            if not ok or self._client is None:
                return []

        try:
            res = await asyncio.to_thread(
                lambda: self._client.get_positions_for_user(
                    segment=self._client.SEGMENT_CASH
                )
            )
            if isinstance(res, list):
                return res
            if isinstance(res, dict):
                return list(res.get("positions") or res.get("data") or [])
        except Exception as exc:
            logger.warning("Failed to fetch live Groww open positions: %s", exc)
        return []

    async def _record_executed_trade(self, row: dict[str, Any]) -> str | None:
        sb = self._get_supabase()
        res = await asyncio.to_thread(
            lambda: sb.table("executed_trades").insert(row).execute()
        )
        data = res.data or []
        if data and isinstance(data[0], dict) and data[0].get("id"):
            return str(data[0]["id"])
        return None

    async def execute_order(
        self, proposal: TradeProposalRecord, live_ltp: float
    ) -> ExecutionResult:
        """Execute a paper trade or live Groww MIS Limit + OCO Smart Order."""
        trading_symbol = self._resolve_trading_symbol(proposal)
        groww_symbol = proposal.groww_symbol or f"NSE-{trading_symbol}"
        filled_price = round(float(live_ltp), 2)

        if getattr(self.settings, "paper_trading", True):
            order_id = f"PAPER-{now_ist().strftime('%Y%m%d')}-{uuid4().hex[:8].upper()}"
            trade_row = {
                "proposal_id": proposal.id,
                "symbol": proposal.symbol,
                "groww_symbol": groww_symbol,
                "side": proposal.side,
                "quantity": proposal.quantity,
                "entry_price": filled_price,
                "stop_loss": round(float(proposal.stop_loss), 2),
                "target_price": round(float(proposal.target_price), 2),
                "is_paper_trade": True,
                "groww_order_id": order_id,
                "status": "OPEN",
            }
            executed_trade_id = await self._record_executed_trade(trade_row)
            msg = f"Paper order executed at {filled_price:.2f}"
            logger.info(
                "Paper trade recorded: symbol=%s side=%s qty=%d price=%.2f order_id=%s",
                proposal.symbol,
                proposal.side,
                proposal.quantity,
                filled_price,
                order_id,
            )
            return ExecutionResult(
                success=True,
                is_paper_trade=True,
                groww_order_id=order_id,
                filled_price=filled_price,
                quantity=proposal.quantity,
                message=msg,
                executed_trade_id=executed_trade_id,
            )

        # Live execution path
        if not self._authenticated or self._client is None:
            ok = await self.refresh_session()
            if not ok or self._client is None:
                return ExecutionResult(
                    success=False,
                    is_paper_trade=False,
                    filled_price=filled_price,
                    quantity=proposal.quantity,
                    message="Groww authentication failed; cannot place live order.",
                )

        tx_type = (
            self._client.TRANSACTION_TYPE_BUY
            if proposal.side == "BUY"
            else self._client.TRANSACTION_TYPE_SELL
        )
        opposite_tx = (
            self._client.TRANSACTION_TYPE_SELL
            if proposal.side == "BUY"
            else self._client.TRANSACTION_TYPE_BUY
        )

        try:
            order_resp = await asyncio.to_thread(
                self._client.place_order,
                segment=self._client.SEGMENT_CASH,
                exchange=self._client.EXCHANGE_NSE,
                trading_symbol=trading_symbol,
                transaction_type=tx_type,
                order_type=self._client.ORDER_TYPE_LIMIT,
                product_type=self._client.PRODUCT_MIS,
                quantity=proposal.quantity,
                price=f"{filled_price:.2f}",
            )
        except Exception as exc:
            logger.error(
                "Live Groww place_order failed for %s: %s", trading_symbol, exc
            )
            return ExecutionResult(
                success=False,
                is_paper_trade=False,
                filled_price=filled_price,
                quantity=proposal.quantity,
                message=f"Groww place_order failed: {exc}",
            )

        groww_order_id = _extract_attr_or_key(
            order_resp, "groww_order_id", "order_id", "id"
        )
        groww_order_id_str = str(groww_order_id) if groww_order_id is not None else None

        gtt_order_id_str: str | None = None
        oco_warning: str | None = None
        sl_order_type = getattr(
            self._client,
            "ORDER_TYPE_STOP_LOSS_MARKET",
            getattr(self._client, "ORDER_TYPE_SL_M", "SL_M"),
        )
        reference_id = f"OCO-{proposal.id[:8]}-{uuid4().hex[:6].upper()}"

        try:
            last_oco_exc: Exception | None = None
            smart_resp = None
            for attempt in range(3):
                try:
                    smart_resp = await asyncio.to_thread(
                        self._client.create_smart_order,
                        smart_order_type=self._client.SMART_ORDER_TYPE_OCO,
                        reference_id=reference_id,
                        segment=self._client.SEGMENT_CASH,
                        trading_symbol=trading_symbol,
                        quantity=proposal.quantity,
                        product_type=self._client.PRODUCT_MIS,
                        exchange=self._client.EXCHANGE_NSE,
                        duration=self._client.VALIDITY_DAY,
                        net_position_quantity=proposal.quantity,
                        transaction_type=opposite_tx,
                        target={
                            "trigger_price": f"{proposal.target_price:.2f}",
                            "order_type": self._client.ORDER_TYPE_LIMIT,
                            "price": f"{proposal.target_price:.2f}",
                        },
                        stop_loss={
                            "trigger_price": f"{proposal.stop_loss:.2f}",
                            "order_type": sl_order_type,
                        },
                    )
                    last_oco_exc = None
                    break
                except Exception as exc:
                    last_oco_exc = exc
                    if attempt < 2:
                        await asyncio.sleep(0.5)

            if last_oco_exc is not None:
                raise last_oco_exc

            gtt_id = _extract_attr_or_key(
                smart_resp, "smart_order_id", "gtt_order_id", "order_id", "id"
            )
            gtt_order_id_str = str(gtt_id) if gtt_id is not None else None
        except Exception as exc:
            oco_warning = f"OCO smart order failed: {exc}"
            logger.error(
                "Primary Groww order %s placed, but OCO failed for %s: %s",
                groww_order_id_str,
                trading_symbol,
                exc,
            )

        trade_row = {
            "proposal_id": proposal.id,
            "symbol": proposal.symbol,
            "groww_symbol": groww_symbol,
            "side": proposal.side,
            "quantity": proposal.quantity,
            "entry_price": filled_price,
            "stop_loss": round(float(proposal.stop_loss), 2),
            "target_price": round(float(proposal.target_price), 2),
            "is_paper_trade": False,
            "groww_order_id": groww_order_id_str,
            "gtt_order_id": gtt_order_id_str,
            "status": "OPEN",
            "metadata": {"oco_warning": oco_warning} if oco_warning else {},
        }
        executed_trade_id = await self._record_executed_trade(trade_row)

        message = f"Live order executed at {filled_price:.2f}"
        if oco_warning:
            message = f"{message} ({oco_warning})"

        return ExecutionResult(
            success=True,
            is_paper_trade=False,
            groww_order_id=groww_order_id_str,
            gtt_order_id=gtt_order_id_str,
            filled_price=filled_price,
            quantity=proposal.quantity,
            message=message,
            executed_trade_id=executed_trade_id,
        )
