"""Telegram Bot notifier and human-in-the-loop inline approval handler."""

from __future__ import annotations

import html
import inspect
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import HTTPException
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from app.db import IST, now_ist
from app.models import ProposalActionResponse, TradeProposalRecord

logger = logging.getLogger(__name__)

ApprovalHandler = Callable[
    [str, Literal["approve", "reject"], Literal["TELEGRAM", "DASHBOARD", "API"]],
    Awaitable[ProposalActionResponse],
]
SystemControlHandler = Callable[
    [Literal["pause", "resume", "status"]],
    Awaitable[str] | str,
]


def _to_ist_string(dt: datetime) -> str:
    """Format a datetime as an IST timestamp string."""
    aware = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return aware.astimezone(IST).strftime("%H:%M:%S IST (%d %b %Y)")


def _extract_error_outcome(exc: Exception) -> tuple[str, str]:
    """Map an HTTPException or runtime error to a Telegram status label and message."""
    if isinstance(exc, HTTPException):
        detail = str(exc.detail)
        if exc.status_code == 410:
            return "EXPIRED", detail
        if exc.status_code == 404:
            return "NOT FOUND", detail
        if exc.status_code == 409:
            lowered = detail.lower()
            if "slippage" in lowered or "exceeded" in lowered:
                return "FAILED", detail
            return "CONFLICT", detail
        return "FAILED", detail
    return "FAILED", str(exc)


class TelegramNotifier:
    """Sends interactive trade proposal cards and processes Approve/Reject callbacks."""

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self._app: Application[Any, Any, Any, Any, Any, Any] | None = None
        self._approval_handler: ApprovalHandler | None = None
        self._system_control_handler: SystemControlHandler | None = None
        self._enabled: bool = False
        self._allowed_user_id: int = 0

    @property
    def is_enabled(self) -> bool:
        """Whether the Telegram bot is initialized and active."""
        return self._enabled and self._app is not None

    def _is_authorized_user(self, update: Update) -> bool:
        """Strictly verify that the Telegram update originates from the allowed user ID."""
        if update.effective_user is None or self._allowed_user_id <= 0:
            return False
        return update.effective_user.id == self._allowed_user_id

    async def start(
        self,
        approval_handler: ApprovalHandler,
        system_control_handler: SystemControlHandler | None = None,
    ) -> None:
        """Initialize and start non-blocking Telegram polling on the active event loop."""
        self._approval_handler = approval_handler
        self._system_control_handler = system_control_handler
        token = str(getattr(self.settings, "telegram_bot_token", "") or "").strip()
        try:
            allowed_user_id = int(
                getattr(self.settings, "telegram_allowed_user_id", 0) or 0
            )
        except (TypeError, ValueError):
            allowed_user_id = 0

        if not token or allowed_user_id <= 0:
            logger.warning(
                "TelegramNotifier disabled: missing telegram_bot_token or invalid telegram_allowed_user_id."
            )
            self._enabled = False
            self._app = None
            return

        self._allowed_user_id = allowed_user_id
        app = Application.builder().token(token).build()
        app.add_handler(CommandHandler(["start", "status"], self._handle_status_command))
        app.add_handler(CommandHandler("pause", self._handle_pause_command))
        app.add_handler(CommandHandler("resume", self._handle_resume_command))
        app.add_handler(CallbackQueryHandler(self._handle_callback))

        try:
            await app.initialize()
            await app.start()
            if app.updater is not None:
                await app.updater.start_polling(drop_pending_updates=True)
            self._app = app
            self._enabled = True
            logger.info(
                "TelegramNotifier started (allowed_user_id=%d).",
                self._allowed_user_id,
            )
        except Exception as exc:
            logger.warning("Failed to start TelegramNotifier cleanly: %s", exc)
            self._app = None
            self._enabled = False

    async def stop(self) -> None:
        """Gracefully stop Telegram polling and shut down the application."""
        app = self._app
        self._app = None
        self._enabled = False
        if app is None:
            return

        try:
            if app.updater is not None and app.updater.running:
                await app.updater.stop()
            if app.running:
                await app.stop()
            await app.shutdown()
            logger.info("TelegramNotifier stopped.")
        except Exception as exc:
            logger.warning("Error while stopping TelegramNotifier: %s", exc)

    def _format_proposal_html(self, proposal: TradeProposalRecord) -> str:
        """Build an HTML trade card summarizing prices, fees, AI agents, and IST expiry."""
        is_paper = bool(getattr(self.settings, "paper_trading", True))
        mode_badge = "📝 [PAPER]" if is_paper else "🔴 [LIVE]"
        side_badge = "🟢 BUY" if proposal.side == "BUY" else "🔻 SELL"
        ttl_seconds = int(getattr(self.settings, "proposal_ttl_seconds", 60) or 60)

        reasoning = proposal.agent_reasoning or {}
        scanner = reasoning.get("scanner") if isinstance(reasoning, dict) else {}
        technical = reasoning.get("technical") if isinstance(reasoning, dict) else {}
        news = reasoning.get("news") if isinstance(reasoning, dict) else {}
        risk = reasoning.get("risk") if isinstance(reasoning, dict) else {}

        scanner = scanner if isinstance(scanner, dict) else {}
        technical = technical if isinstance(technical, dict) else {}
        news = news if isinstance(news, dict) else {}
        risk = risk if isinstance(risk, dict) else {}

        trade_type = str(
            proposal.trade_type
            or ("SWING" if proposal.product_type == "CNC" else "INTRADAY")
        ).upper()
        product_type = str(
            proposal.product_type or ("CNC" if trade_type == "SWING" else "MIS")
        ).upper()
        trade_product = f"{trade_type} · {product_type}"
        strategy_name = str(
            proposal.strategy_name
            or technical.get("strategy_name")
            or scanner.get("strategy_name")
            or "N/A"
        )
        fees = float(proposal.estimated_fees)
        net_rr = (
            float(proposal.net_risk_reward)
            if proposal.net_risk_reward is not None
            else float(risk["net_risk_reward"])
            if isinstance(risk.get("net_risk_reward"), (int, float))
            else float(proposal.risk_reward)
        )

        tech_summary = str(technical.get("summary") or "N/A")
        tech_quality = str(technical.get("setup_quality") or "").strip()
        tech_conf = technical.get("confidence")
        tech_meta_parts = []
        if tech_quality:
            tech_meta_parts.append(tech_quality)
        if isinstance(tech_conf, (int, float)):
            tech_meta_parts.append(f"conf {tech_conf:.0%}")
        tech_meta = f" ({', '.join(tech_meta_parts)})" if tech_meta_parts else ""

        news_summary = str(news.get("summary") or "N/A")
        news_sentiment = str(news.get("sentiment") or "").strip()
        news_flag = str(news.get("risk_flag") or "").strip()
        news_meta_parts = [p for p in (news_sentiment, news_flag) if p and p != "NONE"]
        news_meta = f" ({', '.join(news_meta_parts)})" if news_meta_parts else ""

        risk_parts: list[str] = []
        if isinstance(risk.get("capital_required"), (int, float)):
            risk_parts.append(f"Cap ₹{float(risk['capital_required']):,.2f}")
        if isinstance(risk.get("risk_amount"), (int, float)):
            risk_parts.append(f"Risk ₹{float(risk['risk_amount']):,.2f}")
        if risk.get("open_positions_count") is not None:
            risk_parts.append(f"Open {risk['open_positions_count']}")
        if isinstance(risk.get("daily_realized_pnl"), (int, float)):
            risk_parts.append(f"Day PnL ₹{float(risk['daily_realized_pnl']):,.2f}")
        risk_summary = " | ".join(risk_parts) if risk_parts else "Approved by Risk Manager"

        expiry_ist = _to_ist_string(proposal.expires_at)

        return (
            f"<b>{mode_badge} | {html.escape(proposal.symbol)}</b> — {side_badge}\n"
            f"<b>Type &amp; Product:</b> <code>{html.escape(trade_product)}</code>  |  "
            f"<b>Strategy:</b> <code>{html.escape(strategy_name)}</code>\n"
            f"<b>Qty:</b> <code>{proposal.quantity}</code>  |  "
            f"<b>Net R:R:</b> <code>1:{net_rr:.2f}</code>\n"
            f"<b>Entry:</b> <code>₹{proposal.entry_price:.2f}</code>  |  "
            f"<b>Fees:</b> <code>₹{fees:.2f}</code>\n"
            f"<b>Stop-Loss:</b> <code>₹{proposal.stop_loss:.2f}</code>  |  "
            f"<b>Target:</b> <code>₹{proposal.target_price:.2f}</code>\n\n"
            f"<b>Technical{html.escape(tech_meta)}:</b> {html.escape(tech_summary)}\n"
            f"<b>News{html.escape(news_meta)}:</b> {html.escape(news_summary)}\n"
            f"<b>Risk:</b> {html.escape(risk_summary)}\n\n"
            f"<b>Expires:</b> <code>{html.escape(expiry_ist)}</code> ({ttl_seconds}s window)\n"
            f"<b>ID:</b> <code>{html.escape(proposal.id)}</code>"
        )

    async def send_trade_proposal(self, proposal: TradeProposalRecord) -> None:
        """Send an interactive trade approval card with inline Approve/Reject buttons."""
        if not self.is_enabled or self._app is None:
            logger.debug(
                "Skipping Telegram trade proposal %s; notifier is disabled.", proposal.id
            )
            return

        text = self._format_proposal_html(proposal)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Approve", callback_data=f"approve:{proposal.id}"
                    ),
                    InlineKeyboardButton(
                        "❌ Reject", callback_data=f"reject:{proposal.id}"
                    ),
                ]
            ]
        )

        try:
            await self._app.bot.send_message(
                chat_id=self._allowed_user_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except TelegramError as exc:
            logger.error(
                "Failed to send Telegram proposal %s: %s", proposal.id, exc
            )

    async def send_status_message(self, text: str) -> None:
        """Send a status or EOD notification message to the authorized user."""
        if not self.is_enabled or self._app is None:
            logger.debug("Skipping Telegram status message; notifier is disabled.")
            return

        try:
            await self._app.bot.send_message(
                chat_id=self._allowed_user_id,
                text=text,
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as exc:
            logger.warning("Failed to send Telegram status message: %s", exc)

    async def _handle_system_command(
        self,
        update: Update,
        command: Literal["pause", "resume", "status"],
    ) -> None:
        """Verify authorization and dispatch /status, /pause, or /resume commands."""
        if update.effective_message is None:
            return
        if not self._is_authorized_user(update):
            await update.effective_message.reply_text("Unauthorized user")
            return

        if self._system_control_handler is not None:
            try:
                res = self._system_control_handler(command)
                reply_html = await res if inspect.isawaitable(res) else str(res)
            except Exception as exc:
                logger.warning("Telegram /%s handler failed: %s", command, exc)
                reply_html = f"Failed to execute /{command}: <code>{html.escape(str(exc))}</code>"
            await update.effective_message.reply_text(
                reply_html,
                parse_mode=ParseMode.HTML,
            )
            return

        if command == "status":
            mode = (
                "PAPER"
                if bool(getattr(self.settings, "paper_trading", True))
                else "LIVE"
            )
            await update.effective_message.reply_text(
                f"Trading Agent online.\n"
                f"<b>Mode:</b> <code>{mode}</code>\n"
                f"<b>Trading State:</b> <code>ACTIVE</code>\n"
                f"<b>Daily PnL:</b> <code>₹0.00</code>\n"
                f"<b>Consecutive Losses:</b> <code>0</code>\n"
                f"<b>Time:</b> <code>{_to_ist_string(now_ist())}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        await update.effective_message.reply_text(
            f"Cannot /{command}: system control handler unavailable.",
        )

    async def _handle_status_command(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /start and /status commands from the authorized operator."""
        await self._handle_system_command(update, "status")

    async def _handle_pause_command(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /pause command from the authorized operator."""
        await self._handle_system_command(update, "pause")

    async def _handle_resume_command(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /resume command from the authorized operator."""
        await self._handle_system_command(update, "resume")

    async def _handle_callback(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle Approve/Reject inline button presses with strict user ID verification."""
        query = update.callback_query
        if query is None:
            return

        if not self._is_authorized_user(update):
            await query.answer("Unauthorized user", show_alert=True)
            return

        raw_data = (query.data or "").strip()
        if ":" not in raw_data:
            await query.answer("Invalid callback action", show_alert=True)
            return

        action_str, proposal_id = raw_data.split(":", 1)
        if action_str not in ("approve", "reject") or not proposal_id:
            await query.answer("Invalid callback payload", show_alert=True)
            return

        if self._approval_handler is None:
            await query.answer("Approval handler unavailable", show_alert=True)
            return

        action: Literal["approve", "reject"] = (
            "approve" if action_str == "approve" else "reject"
        )
        await query.answer(f"Processing {action}...")

        default_paper = bool(getattr(self.settings, "paper_trading", True))
        status_label: str
        detail_msg: str
        order_id: str | None = None
        slippage_pct: float | None = None
        is_paper = default_paper

        try:
            resp = await self._approval_handler(proposal_id, action, "TELEGRAM")
            status_label = resp.status
            detail_msg = resp.message
            order_id = resp.groww_order_id
            slippage_pct = resp.slippage_pct
            if resp.is_paper_trade is not None:
                is_paper = resp.is_paper_trade
        except Exception as exc:
            status_label, detail_msg = _extract_error_outcome(exc)
            logger.warning(
                "Telegram callback %s for proposal %s resulted in %s: %s",
                action,
                proposal_id,
                status_label,
                detail_msg,
            )

        mode_label = "PAPER" if is_paper else "LIVE"
        footer_lines = [
            "━━━━━━━━━━━━━━━━━━━━",
            f"<b>Decision:</b> <code>{html.escape(status_label)}</code> ({mode_label})",
        ]
        if order_id:
            footer_lines.append(f"<b>Order ID:</b> <code>{html.escape(order_id)}</code>")
        if slippage_pct is not None:
            footer_lines.append(f"<b>Slippage:</b> <code>{slippage_pct:.2f}%</code>")
        footer_lines.append(f"<b>Info:</b> {html.escape(detail_msg)}")
        footer_lines.append(f"<b>At:</b> <code>{_to_ist_string(now_ist())}</code>")
        footer = "\n".join(footer_lines)

        msg = query.message
        base_html = getattr(msg, "text_html", None) or html.escape(
            getattr(msg, "text", "") or ""
        )
        updated_text = f"{base_html}\n\n{footer}" if base_html else footer

        try:
            await query.edit_message_text(
                text=updated_text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
        except BadRequest as exc:
            logger.warning("Could not edit Telegram message text: %s", exc)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except TelegramError:
                pass
        except TelegramError as exc:
            logger.warning("Failed updating Telegram callback message: %s", exc)
