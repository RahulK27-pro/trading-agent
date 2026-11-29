"""Groww TOTP session management, margin/positions queries, and paper/live order execution."""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any
from uuid import uuid4

import pyotp
from supabase import Client

try:
    from growwapi import GrowwAPI
except ImportError:  # pragma: no cover - optional in environments without SDK
    GrowwAPI = None  # type: ignore[assignment]

from app.db import get_supabase, now_ist, now_utc
from app.models import ExecutionResult, SystemStateRecord, TradeProposalRecord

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

    def _default_system_state(self) -> SystemStateRecord:
        base_capital = float(getattr(self.settings, "total_capital", 2000.0))
        return SystemStateRecord(
            id="default",
            account_equity=base_capital,
            peak_equity=base_capital,
            last_close_equity=base_capital,
        )

    async def get_system_state(self) -> SystemStateRecord:
        """Read singleton ``id='default'`` row from ``system_state`` with safe fallback."""
        try:
            sb = self._get_supabase()
            res = await asyncio.to_thread(
                lambda: sb.table("system_state")
                .select("*")
                .eq("id", "default")
                .execute()
            )
            rows = list(res.data or [])
            if rows and isinstance(rows[0], dict):
                return SystemStateRecord(**rows[0])
        except Exception as exc:
            logger.debug("Falling back to default SystemStateRecord: %s", exc)
        return self._default_system_state()

    async def update_system_state(
        self, updates: dict[str, Any]
    ) -> SystemStateRecord:
        """Update or initialize singleton ``id='default'`` row in ``system_state``."""
        clean_updates: dict[str, Any] = {}
        for key, value in updates.items():
            if isinstance(value, date):
                clean_updates[key] = value.isoformat()
            else:
                clean_updates[key] = value

        current = await self.get_system_state()
        merged = current.model_dump()
        merged.update(clean_updates)
        if isinstance(merged.get("last_trading_date"), date):
            merged["last_trading_date"] = merged["last_trading_date"].isoformat()

        try:
            sb = self._get_supabase()
            existing = await asyncio.to_thread(
                lambda: sb.table("system_state")
                .select("id")
                .eq("id", "default")
                .execute()
            )
            if existing.data:
                res = await asyncio.to_thread(
                    lambda: sb.table("system_state")
                    .update(clean_updates)
                    .eq("id", "default")
                    .execute()
                )
            else:
                insert_payload = {
                    "id": "default",
                    "trading_mode": merged.get("trading_mode", "ACTIVE"),
                    "paused_reason": merged.get("paused_reason"),
                    "account_equity": float(merged.get("account_equity", 2000.0)),
                    "peak_equity": float(merged.get("peak_equity", 2000.0)),
                    "last_close_equity": float(merged.get("last_close_equity", 2000.0)),
                    "daily_realized_pnl": float(merged.get("daily_realized_pnl", 0.0)),
                    "consecutive_losses": int(merged.get("consecutive_losses", 0)),
                    "daily_swing_entries": int(merged.get("daily_swing_entries", 0)),
                    "daily_intraday_entries": int(
                        merged.get("daily_intraday_entries", 0)
                    ),
                    "last_trading_date": merged.get("last_trading_date"),
                }
                res = await asyncio.to_thread(
                    lambda: sb.table("system_state").insert(insert_payload).execute()
                )
            rows = list(res.data or [])
            if rows and isinstance(rows[0], dict):
                return SystemStateRecord(**rows[0])
        except Exception as exc:
            logger.debug("Unable to persist system_state update: %s", exc)

        return SystemStateRecord(**merged)

    def _resolve_fee(self, product_type: str, explicit_fee: float | None) -> float:
        if explicit_fee is not None:
            return float(explicit_fee)
        if product_type == "CNC":
            return float(getattr(self.settings, "cnc_round_trip_fee", 39.70))
        return float(getattr(self.settings, "mis_round_trip_fee", 13.20))

    async def execute_order(
        self, proposal: TradeProposalRecord, live_ltp: float
    ) -> ExecutionResult:
        """Execute a paper trade or live Groww CNC/MIS Limit + OCO Smart Order."""
        trading_symbol = self._resolve_trading_symbol(proposal)
        groww_symbol = proposal.groww_symbol or f"NSE-{trading_symbol}"
        filled_price = round(float(live_ltp), 2)
        is_swing = proposal.trade_type == "SWING" or proposal.product_type == "CNC"
        product_type_str = "CNC" if is_swing else "MIS"
        trade_type_str = proposal.trade_type or ("SWING" if is_swing else "INTRADAY")
        estimated_fees = round(
            self._resolve_fee(product_type_str, proposal.estimated_fees), 2
        )
        initial_sl = round(float(proposal.stop_loss), 2)
        target_price = round(float(proposal.target_price), 2)

        if getattr(self.settings, "paper_trading", True):
            order_id = f"PAPER-{now_ist().strftime('%Y%m%d')}-{uuid4().hex[:8].upper()}"
            trade_row = {
                "proposal_id": proposal.id,
                "symbol": proposal.symbol,
                "groww_symbol": groww_symbol,
                "side": proposal.side,
                "trade_type": trade_type_str,
                "product_type": product_type_str,
                "strategy_name": proposal.strategy_name,
                "quantity": proposal.quantity,
                "entry_price": filled_price,
                "stop_loss": initial_sl,
                "initial_stop_loss": initial_sl,
                "target_price": target_price,
                "estimated_fees": estimated_fees,
                "breakeven_locked": False,
                "is_paper_trade": True,
                "groww_order_id": order_id,
                "status": "OPEN",
            }
            executed_trade_id = await self._record_executed_trade(trade_row)
            await self._increment_daily_entry_counter(trade_type_str)
            msg = f"Paper order executed at {filled_price:.2f}"
            logger.info(
                "Paper trade recorded: symbol=%s side=%s type=%s qty=%d price=%.2f order_id=%s",
                proposal.symbol,
                proposal.side,
                product_type_str,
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
        groww_product = (
            self._client.PRODUCT_CNC if is_swing else self._client.PRODUCT_MIS
        )

        try:
            order_resp = await asyncio.to_thread(
                self._client.place_order,
                segment=self._client.SEGMENT_CASH,
                exchange=self._client.EXCHANGE_NSE,
                trading_symbol=trading_symbol,
                transaction_type=tx_type,
                order_type=self._client.ORDER_TYPE_LIMIT,
                product_type=groww_product,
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
                        product_type=groww_product,
                        exchange=self._client.EXCHANGE_NSE,
                        duration=self._client.VALIDITY_DAY,
                        net_position_quantity=proposal.quantity,
                        transaction_type=opposite_tx,
                        target={
                            "trigger_price": f"{target_price:.2f}",
                            "order_type": self._client.ORDER_TYPE_LIMIT,
                            "price": f"{target_price:.2f}",
                        },
                        stop_loss={
                            "trigger_price": f"{initial_sl:.2f}",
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
            "trade_type": trade_type_str,
            "product_type": product_type_str,
            "strategy_name": proposal.strategy_name,
            "quantity": proposal.quantity,
            "entry_price": filled_price,
            "stop_loss": initial_sl,
            "initial_stop_loss": initial_sl,
            "target_price": target_price,
            "estimated_fees": estimated_fees,
            "breakeven_locked": False,
            "is_paper_trade": False,
            "groww_order_id": groww_order_id_str,
            "gtt_order_id": gtt_order_id_str,
            "status": "OPEN",
            "metadata": {"oco_warning": oco_warning} if oco_warning else {},
        }
        executed_trade_id = await self._record_executed_trade(trade_row)
        await self._increment_daily_entry_counter(trade_type_str)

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

    async def _increment_daily_entry_counter(self, trade_type: str) -> None:
        state = await self.get_system_state()
        if trade_type == "SWING":
            await self.update_system_state(
                {"daily_swing_entries": state.daily_swing_entries + 1}
            )
        else:
            await self.update_system_state(
                {"daily_intraday_entries": state.daily_intraday_entries + 1}
            )

    async def _get_live_holdings(self) -> list[dict[str, Any]]:
        if not self._authenticated or self._client is None:
            ok = await self.refresh_session()
            if not ok or self._client is None:
                return []
        try:
            res = await asyncio.to_thread(self._client.get_holdings_for_user)
            if isinstance(res, list):
                return res
            if isinstance(res, dict):
                return list(res.get("holdings") or res.get("data") or [])
        except Exception as exc:
            logger.warning("Failed to fetch Groww holdings: %s", exc)
        return []

    async def get_account_equity(self) -> float:
        """Return current account equity (paper system_state or live Groww margin + holdings)."""
        if getattr(self.settings, "paper_trading", True):
            state = await self.get_system_state()
            return float(state.account_equity)

        if not self._authenticated or self._client is None:
            ok = await self.refresh_session()
            if not ok or self._client is None:
                state = await self.get_system_state()
                return float(state.account_equity)

        margin = await self.get_available_margin()
        holdings = await self._get_live_holdings()
        holdings_value = 0.0
        for item in holdings:
            if not isinstance(item, dict):
                continue
            qty = float(
                _extract_attr_or_key(
                    item,
                    "quantity",
                    "net_quantity",
                    "free_quantity",
                    "demat_free_quantity",
                )
                or 0.0
            )
            price = float(
                _extract_attr_or_key(
                    item, "current_price", "ltp", "close_price", "average_price"
                )
                or 0.0
            )
            if qty > 0 and price > 0:
                holdings_value += qty * price

        return round(float(margin + holdings_value), 2)

    @staticmethod
    def _normalize_broker_symbol(item: dict[str, Any]) -> str:
        raw = str(
            _extract_attr_or_key(item, "trading_symbol", "symbol", "groww_symbol") or ""
        ).strip().upper()
        return raw[4:] if raw.startswith("NSE-") else raw

    async def reconcile_with_groww(self) -> dict[str, Any]:
        """Reconcile open Supabase live trades with Groww positions/holdings ('Groww always wins')."""
        if getattr(self.settings, "paper_trading", True):
            return {"mode": "paper", "checked": 0, "reconciled": 0, "closed_trade_ids": []}

        if not self._authenticated or self._client is None:
            ok = await self.refresh_session()
            if not ok or self._client is None:
                return {"mode": "live", "checked": 0, "reconciled": 0, "error": "unauthenticated"}

        sb = self._get_supabase()
        open_res = await asyncio.to_thread(
            lambda: sb.table("executed_trades")
            .select("*")
            .eq("status", "OPEN")
            .eq("is_paper_trade", False)
            .execute()
        )
        open_trades = list(open_res.data or [])
        if not open_trades:
            return {"mode": "live", "checked": 0, "reconciled": 0, "closed_trade_ids": []}

        positions = await self.get_open_positions()
        holdings = await self._get_live_holdings()

        active_pos_qty: dict[str, float] = {}
        for pos in positions:
            if not isinstance(pos, dict):
                continue
            sym = self._normalize_broker_symbol(pos)
            qty = float(
                _extract_attr_or_key(pos, "net_quantity", "quantity", "qty") or 0.0
            )
            if sym and abs(qty) > 0:
                active_pos_qty[sym] = active_pos_qty.get(sym, 0.0) + abs(qty)

        active_holding_qty: dict[str, float] = {}
        for h in holdings:
            if not isinstance(h, dict):
                continue
            sym = self._normalize_broker_symbol(h)
            qty = float(
                _extract_attr_or_key(
                    h, "quantity", "free_quantity", "t1_quantity", "demat_free_quantity"
                )
                or 0.0
            )
            if sym and qty > 0:
                active_holding_qty[sym] = active_holding_qty.get(sym, 0.0) + qty

        pending_order_syms: set[str] = set()
        if hasattr(self._client, "get_order_list"):
            try:
                orders_resp = await asyncio.to_thread(
                    self._client.get_order_list, segment=self._client.SEGMENT_CASH
                )
                order_items = (
                    orders_resp
                    if isinstance(orders_resp, list)
                    else list(
                        (orders_resp or {}).get("order_list")
                        or (orders_resp or {}).get("orders")
                        or (orders_resp or {}).get("data")
                        or []
                    )
                )
                for order in order_items:
                    if not isinstance(order, dict):
                        continue
                    status = str(order.get("order_status") or order.get("status") or "").upper()
                    if status in ("OPEN", "PENDING", "TRIGGER_PENDING", "ACKED", "NEW"):
                        sym = self._normalize_broker_symbol(order)
                        if sym:
                            pending_order_syms.add(sym)
            except Exception as exc:
                logger.debug("Groww get_order_list skipped during reconcile: %s", exc)

        closed_ids: list[str] = []
        now_iso = now_utc().isoformat()
        for trade in open_trades:
            sym = self._normalize_broker_symbol(trade)
            product_type = str(trade.get("product_type") or "MIS").upper()
            still_present = (
                active_pos_qty.get(sym, 0.0) > 0
                or sym in pending_order_syms
                or (product_type == "CNC" and active_holding_qty.get(sym, 0.0) > 0)
            )
            if not still_present and trade.get("id"):
                trade_id = str(trade["id"])
                await asyncio.to_thread(
                    lambda tid=trade_id: sb.table("executed_trades")
                    .update(
                        {
                            "status": "CLOSED",
                            "exit_reason": "BROKER_RECONCILED",
                            "closed_at": now_iso,
                        }
                    )
                    .eq("id", tid)
                    .execute()
                )
                closed_ids.append(trade_id)
                logger.warning(
                    "Reconciled missing live Groww position %s (%s) -> CLOSED (BROKER_RECONCILED).",
                    sym,
                    trade_id,
                )

        return {
            "mode": "live",
            "checked": len(open_trades),
            "reconciled": len(closed_ids),
            "closed_trade_ids": closed_ids,
        }

    async def exit_position(
        self, trade_row: dict[str, Any], exit_price: float, exit_reason: str
    ) -> dict[str, Any]:
        """Exit an open position (live market order or paper fill) and update ledger & circuit breakers."""
        trade_id = str(trade_row.get("id") or "")
        symbol = str(trade_row.get("symbol") or "")
        groww_symbol = str(trade_row.get("groww_symbol") or f"NSE-{symbol}")
        trading_symbol = (
            groww_symbol[4:] if groww_symbol.startswith("NSE-") else groww_symbol
        )
        side = str(trade_row.get("side") or "BUY").upper()
        trade_type = str(trade_row.get("trade_type") or "INTRADAY").upper()
        product_type = str(
            trade_row.get("product_type")
            or ("CNC" if trade_type == "SWING" else "MIS")
        ).upper()
        qty = int(trade_row.get("quantity") or 0)
        entry_price = float(trade_row.get("entry_price") or 0.0)
        resolved_exit = round(float(exit_price), 2)
        fee = self._resolve_fee(product_type, trade_row.get("estimated_fees"))

        is_paper = getattr(self.settings, "paper_trading", True) or bool(
            trade_row.get("is_paper_trade", False)
        )

        if not is_paper:
            if not self._authenticated or self._client is None:
                ok = await self.refresh_session()
                if not ok or self._client is None:
                    raise RuntimeError(
                        f"Groww authentication failed; cannot exit live position {symbol}."
                    )

            gtt_order_id = trade_row.get("gtt_order_id")
            if gtt_order_id and hasattr(self._client, "cancel_smart_order"):
                try:
                    await asyncio.to_thread(
                        self._client.cancel_smart_order,
                        segment=self._client.SEGMENT_CASH,
                        smart_order_id=str(gtt_order_id),
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to cancel smart order %s for %s: %s",
                        gtt_order_id,
                        symbol,
                        exc,
                    )

            opposite_tx = (
                self._client.TRANSACTION_TYPE_SELL
                if side == "BUY"
                else self._client.TRANSACTION_TYPE_BUY
            )
            groww_product = (
                self._client.PRODUCT_CNC
                if product_type == "CNC"
                else self._client.PRODUCT_MIS
            )
            market_order_type = getattr(self._client, "ORDER_TYPE_MARKET", "MARKET")
            await asyncio.to_thread(
                self._client.place_order,
                segment=self._client.SEGMENT_CASH,
                exchange=self._client.EXCHANGE_NSE,
                trading_symbol=trading_symbol,
                transaction_type=opposite_tx,
                order_type=market_order_type,
                product_type=groww_product,
                quantity=qty,
            )

        gross_pnl = (
            (resolved_exit - entry_price) * qty
            if side == "BUY"
            else (entry_price - resolved_exit) * qty
        )
        net_pnl = round(gross_pnl - fee, 2)

        if trade_id:
            sb = self._get_supabase()
            await asyncio.to_thread(
                lambda: sb.table("executed_trades")
                .update(
                    {
                        "status": "CLOSED",
                        "exit_price": resolved_exit,
                        "pnl": net_pnl,
                        "exit_reason": exit_reason,
                        "closed_at": now_utc().isoformat(),
                    }
                )
                .eq("id", trade_id)
                .execute()
            )

        state = await self.get_system_state()
        new_daily_pnl = round(state.daily_realized_pnl + net_pnl, 2)
        new_equity = round(state.account_equity + net_pnl, 2)
        new_peak = round(max(state.peak_equity, new_equity), 2)
        if net_pnl > 0:
            new_losses = 0
        elif net_pnl < 0:
            new_losses = state.consecutive_losses + 1
        else:
            new_losses = state.consecutive_losses

        state_updates: dict[str, Any] = {
            "daily_realized_pnl": new_daily_pnl,
            "account_equity": new_equity,
            "peak_equity": new_peak,
            "consecutive_losses": new_losses,
        }

        drawdown_pct = (
            ((new_peak - new_equity) / new_peak) * 100.0 if new_peak > 0 else 0.0
        )
        max_drawdown = float(getattr(self.settings, "drawdown_pause_pct", 15.0))
        max_daily_loss = abs(float(getattr(self.settings, "max_daily_loss", 100.0)))

        if drawdown_pct >= max_drawdown:
            state_updates["trading_mode"] = "PAUSED"
            state_updates["paused_reason"] = (
                f"Drawdown {drawdown_pct:.2f}% >= {max_drawdown:.1f}% limit"
            )
        elif state.trading_mode != "PAUSED" and (
            new_daily_pnl <= -max_daily_loss or new_losses >= 2
        ):
            state_updates["trading_mode"] = "LOCKED_DAILY"

        await self.update_system_state(state_updates)
        logger.info(
            "Exited position %s (%s): exit=%.2f pnl=%.2f reason=%s",
            symbol,
            trade_id,
            resolved_exit,
            net_pnl,
            exit_reason,
        )
        return {
            "trade_id": trade_id,
            "symbol": symbol,
            "exit_price": resolved_exit,
            "pnl": net_pnl,
            "exit_reason": exit_reason,
        }

    async def lock_breakeven_stop(self, trade_row: dict[str, Any]) -> bool:
        """Move stop-loss to entry +/- (fee / qty) and mark ``breakeven_locked=True``."""
        trade_id = str(trade_row.get("id") or "")
        qty = int(trade_row.get("quantity") or 0)
        entry_price = float(trade_row.get("entry_price") or 0.0)
        if not trade_id or qty <= 0 or entry_price <= 0:
            return False

        side = str(trade_row.get("side") or "BUY").upper()
        trade_type = str(trade_row.get("trade_type") or "INTRADAY").upper()
        product_type = str(
            trade_row.get("product_type")
            or ("CNC" if trade_type == "SWING" else "MIS")
        ).upper()
        fee = self._resolve_fee(product_type, trade_row.get("estimated_fees"))
        fee_per_share = fee / qty
        new_sl = (
            round(entry_price + fee_per_share, 2)
            if side == "BUY"
            else round(max(0.01, entry_price - fee_per_share), 2)
        )

        is_paper = getattr(self.settings, "paper_trading", True) or bool(
            trade_row.get("is_paper_trade", False)
        )
        gtt_order_id = trade_row.get("gtt_order_id")
        if (
            not is_paper
            and gtt_order_id
            and self._authenticated
            and self._client is not None
        ):
            sl_order_type = getattr(
                self._client,
                "ORDER_TYPE_STOP_LOSS_MARKET",
                getattr(self._client, "ORDER_TYPE_SL_M", "SL_M"),
            )
            try:
                if hasattr(self._client, "modify_smart_order"):
                    await asyncio.to_thread(
                        self._client.modify_smart_order,
                        segment=self._client.SEGMENT_CASH,
                        smart_order_id=str(gtt_order_id),
                        stop_loss={
                            "trigger_price": f"{new_sl:.2f}",
                            "order_type": sl_order_type,
                        },
                    )
            except Exception as exc:
                logger.warning(
                    "Failed to update live smart order %s for breakeven lock: %s",
                    gtt_order_id,
                    exc,
                )

        sb = self._get_supabase()
        await asyncio.to_thread(
            lambda: sb.table("executed_trades")
            .update({"stop_loss": new_sl, "breakeven_locked": True})
            .eq("id", trade_id)
            .execute()
        )
        logger.info(
            "Breakeven stop locked for %s (%s): stop_loss=%.2f",
            trade_row.get("symbol"),
            trade_id,
            new_sl,
        )
        return True
