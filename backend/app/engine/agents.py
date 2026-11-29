"""Multi-agent AI evaluation pipeline (Gemini 2.5 Technical + News + Python Risk Manager)."""

from __future__ import annotations

import asyncio
import logging
import xml.etree.ElementTree as ET
from datetime import timedelta
from typing import Any, TypeVar
from urllib.parse import quote_plus
from uuid import uuid4

import httpx
from pydantic import BaseModel
from supabase import Client

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError:  # pragma: no cover - optional in environments without SDK
    genai = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]

from app.broker.groww_exec import GrowwExecutor
from app.broker.upstox_feed import NIFTY_50_KEY, UpstoxFeedManager
from app.db import get_supabase, now_ist, now_utc
from app.models import (
    AgentReasoning,
    Candle,
    NewsSentimentResult,
    RiskAssessment,
    ScannerTrigger,
    TechnicalPrediction,
    TradeProposalRecord,
)

logger = logging.getLogger(__name__)

_ModelT = TypeVar("_ModelT", bound=BaseModel)

GOOGLE_NEWS_RSS_URL = (
    "https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en"
)
MIN_RISK_REWARD = 2.0


def _strip_json_fences(raw_text: str) -> str:
    """Strip optional markdown code fences around JSON text."""
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _parse_structured_response(response: Any, schema_cls: type[_ModelT]) -> _ModelT:
    """Extract and validate a Pydantic model from a Gemini response or mock."""
    if isinstance(response, schema_cls):
        return response

    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, schema_cls):
        return parsed
    if isinstance(parsed, dict):
        return schema_cls.model_validate(parsed)

    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        return schema_cls.model_validate_json(_strip_json_fences(text))

    raise ValueError(f"Unable to parse structured {schema_cls.__name__} from Gemini response.")


def _format_candles_compact(candles: list[Candle], max_rows: int = 20) -> str:
    """Format candles into compact pipe-delimited OHLCV lines for LLM prompts."""
    if not candles:
        return "None"
    subset = candles[-max_rows:]
    lines = [
        f"{c.timestamp.strftime('%Y-%m-%d %H:%M')}|O:{c.open:.2f}|H:{c.high:.2f}|"
        f"L:{c.low:.2f}|C:{c.close:.2f}|V:{c.volume}"
        for c in subset
    ]
    return "\n".join(lines)


class MultiAgentPipeline:
    """Coordinates Technical AI, News AI, and deterministic Risk Manager checks."""

    def __init__(
        self,
        settings: Any,
        upstox_feed: UpstoxFeedManager,
        groww_exec: GrowwExecutor,
        supabase_client: Client | None = None,
        gemini_client: Any | None = None,
    ) -> None:
        self.settings = settings
        self.upstox_feed = upstox_feed
        self.groww_exec = groww_exec
        self._supabase = supabase_client
        self._gemini_client = gemini_client

    def _get_supabase(self) -> Client:
        return self._supabase if self._supabase is not None else get_supabase()

    def _get_gemini_client(self) -> Any | None:
        if self._gemini_client is not None:
            return self._gemini_client

        api_key = str(getattr(self.settings, "gemini_api_key", "") or "").strip()
        if not api_key:
            return None
        if genai is None:
            logger.warning("google-genai SDK is not installed.")
            return None

        self._gemini_client = genai.Client(api_key=api_key)
        return self._gemini_client

    async def _generate_structured(
        self, prompt: str, schema_cls: type[_ModelT]
    ) -> _ModelT:
        client = self._get_gemini_client()
        if client is None:
            raise RuntimeError("Gemini client unavailable (missing API key or SDK).")

        primary_model = str(
            getattr(self.settings, "gemini_model", "gemini-3.5-flash")
            or "gemini-3.5-flash"
        )
        candidate_models = list(
            dict.fromkeys([primary_model, "gemini-3.5-flash", "gemini-flash-latest"])
        )
        if genai_types is not None:
            config: Any = genai_types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema_cls,
                temperature=0.1,
            )
        else:
            config = {
                "response_mime_type": "application/json",
                "response_schema": schema_cls,
            }

        last_exc: Exception | None = None
        for idx, model in enumerate(candidate_models):
            try:
                response = await client.aio.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=config,
                )
                return _parse_structured_response(response, schema_cls)
            except Exception as exc:
                last_exc = exc
                err_str = str(exc)
                is_retryable = any(
                    code in err_str
                    for code in ("404", "503", "NOT_FOUND", "UNAVAILABLE")
                )
                if idx + 1 < len(candidate_models) and is_retryable:
                    logger.warning(
                        "Gemini model %s unavailable (%s); falling back to %s.",
                        model,
                        err_str[:120],
                        candidate_models[idx + 1],
                    )
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    async def _safe_fetch_historical(
        self,
        upstox_key: str,
        interval: str,
        count: int,
    ) -> list[Candle]:
        try:
            return list(
                await self.upstox_feed.fetch_historical_candles(
                    upstox_key,
                    interval=interval,  # type: ignore[arg-type]
                    count=count,
                )
            )
        except Exception as exc:
            logger.debug(
                "Historical candle fetch failed for %s (%s): %s",
                upstox_key,
                interval,
                exc,
            )
            return []

    @staticmethod
    def _fallback_technical_prediction(
        trigger: ScannerTrigger, reason: str
    ) -> TechnicalPrediction:
        entry = max(float(trigger.trigger_price), 0.05)
        if trigger.side_bias == "BUY":
            sl = round(max(entry * 0.99, 0.01), 2)
            target = round(entry * 1.02, 2)
        else:
            sl = round(entry * 1.01, 2)
            target = round(max(entry * 0.98, 0.01), 2)

        return TechnicalPrediction(
            approved=False,
            side=trigger.side_bias,
            confidence=0.0,
            entry_price=round(entry, 2),
            stop_loss=sl,
            target_price=target,
            nifty_trend="SIDEWAYS",
            setup_quality="WEAK",
            summary=reason,
        )

    async def _run_technical_agent(
        self, trigger: ScannerTrigger
    ) -> TechnicalPrediction:
        """Analyze multi-timeframe price action and Nifty 50 context via Gemini."""
        stock_5m, stock_15m, stock_day, nifty_5m, nifty_15m = await asyncio.gather(
            self._safe_fetch_historical(trigger.upstox_key, "5minute", 30),
            self._safe_fetch_historical(trigger.upstox_key, "15minute", 30),
            self._safe_fetch_historical(trigger.upstox_key, "day", 20),
            self._safe_fetch_historical(NIFTY_50_KEY, "5minute", 20),
            self._safe_fetch_historical(NIFTY_50_KEY, "15minute", 20),
        )

        if not stock_5m:
            stock_5m = self.upstox_feed.get_candles(trigger.upstox_key, "5m", 30)
        if not stock_5m:
            stock_5m = self.upstox_feed.get_candles(trigger.upstox_key, "1m", 30)

        if not nifty_5m:
            nifty_5m = self.upstox_feed.get_candles(NIFTY_50_KEY, "5m", 20)
        if not nifty_5m:
            nifty_5m = self.upstox_feed.get_candles(NIFTY_50_KEY, "1m", 20)

        prompt = (
            "You are an institutional Indian NSE intraday technical analyst.\n"
            "Evaluate this quant scanner trigger strictly for intraday MIS execution.\n"
            "Approve ONLY if multi-timeframe structure, Nifty 50 alignment, and risk-reward (>= 2.0) are clean.\n"
            "For BUY: stop_loss < entry_price < target_price. For SELL: target_price < entry_price < stop_loss.\n\n"
            f"TRIGGER:\n"
            f"- Symbol: {trigger.symbol} ({trigger.upstox_key})\n"
            f"- Side Bias: {trigger.side_bias}\n"
            f"- Trigger Price: {trigger.trigger_price:.2f}\n"
            f"- VWAP: {trigger.vwap:.2f} | EMA9: {trigger.ema_9:.2f} | EMA21: {trigger.ema_21:.2f}\n"
            f"- RSI(14): {trigger.rsi_14:.2f} | Volume Ratio: {trigger.volume_ratio:.2f}x\n"
            f"- Reasons: {', '.join(trigger.reasons)}\n\n"
            f"STOCK 5m CANDLES (latest 30):\n{_format_candles_compact(stock_5m, 30)}\n\n"
            f"STOCK 15m CANDLES (latest 20):\n{_format_candles_compact(stock_15m, 20)}\n\n"
            f"STOCK DAILY CANDLES (latest 15):\n{_format_candles_compact(stock_day, 15)}\n\n"
            f"NIFTY 50 5m CANDLES (latest 20):\n{_format_candles_compact(nifty_5m, 20)}\n\n"
            f"NIFTY 50 15m CANDLES (latest 15):\n{_format_candles_compact(nifty_15m, 15)}\n"
        )

        try:
            return await self._generate_structured(prompt, TechnicalPrediction)
        except Exception as exc:
            logger.warning(
                "Technical agent failed closed for %s: %s", trigger.symbol, exc
            )
            return self._fallback_technical_prediction(
                trigger, f"Technical agent failed closed: {exc}"
            )

    async def _fetch_stock_headlines(self, symbol: str) -> list[str]:
        """Fetch up to 8 recent Google News RSS headlines for the NSE symbol."""
        query = quote_plus(f"{symbol} NSE stock")
        url = GOOGLE_NEWS_RSS_URL.format(query=query)

        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                resp = await client.get(url)
                resp.raise_for_status()
            root = ET.fromstring(resp.text)
        except Exception as exc:
            logger.debug("Headline fetch failed for %s: %s", symbol, exc)
            return []

        headlines: list[str] = []
        for title_el in root.findall(".//item/title"):
            if title_el.text:
                cleaned = title_el.text.strip()
                if cleaned:
                    headlines.append(cleaned)
            if len(headlines) >= 8:
                break
        return headlines

    async def _run_news_agent(
        self, trigger: ScannerTrigger
    ) -> NewsSentimentResult:
        """Screen recent headlines for earnings, regulatory, or adverse event risks."""
        headlines = await self._fetch_stock_headlines(trigger.symbol)
        headlines_block = (
            "\n".join(f"- {h}" for h in headlines)
            if headlines
            else "No recent headlines found."
        )

        prompt = (
            "You are an Indian equity event-risk and news sentiment analyst.\n"
            f"Evaluate headlines for {trigger.symbol} ({trigger.side_bias} intraday setup).\n"
            "Flag risk_flag as EARNINGS_IMMINENT, ADVERSE_NEWS, or REGULATORY if any headline indicates "
            "upcoming/just-released earnings, SEBI/regulatory action, fraud, downgrade, or major adverse shock.\n"
            "Set approved=false whenever risk_flag != NONE or sentiment strongly contradicts the trade.\n\n"
            f"HEADLINES:\n{headlines_block}\n"
        )

        try:
            result = await self._generate_structured(prompt, NewsSentimentResult)
            updates: dict[str, Any] = {}
            if not result.headlines and headlines:
                updates["headlines"] = headlines
            if result.risk_flag != "NONE" and result.approved:
                updates["approved"] = False
                updates["summary"] = (
                    f"{result.summary} (Rejected due to risk_flag={result.risk_flag})"
                ).strip()
            return result.model_copy(update=updates) if updates else result
        except Exception as exc:
            logger.warning(
                "News agent failed closed for %s: %s", trigger.symbol, exc
            )
            return NewsSentimentResult(
                approved=False,
                sentiment="NEUTRAL",
                risk_flag="NONE",
                headlines=headlines,
                summary=f"News agent failed closed: {exc}",
            )

    @staticmethod
    def _reject_risk(
        reason: str,
        *,
        daily_realized_pnl: float = 0.0,
        open_positions_count: int = 0,
        available_margin: float = 0.0,
        risk_reward: float = 0.0,
    ) -> RiskAssessment:
        return RiskAssessment(
            approved=False,
            quantity=0,
            capital_required=0.0,
            risk_amount=0.0,
            risk_reward=max(0.0, round(risk_reward, 2)),
            available_margin=max(0.0, round(available_margin, 2)),
            open_positions_count=max(0, open_positions_count),
            daily_realized_pnl=round(daily_realized_pnl, 2),
            rejection_reason=reason,
        )

    async def _fetch_daily_realized_pnl(self) -> tuple[float, str | None]:
        """Sum today's IST realized PnL from Supabase `executed_trades`."""
        try:
            sb = self._get_supabase()
        except RuntimeError as exc:
            logger.warning("Supabase unavailable for daily PnL check: %s", exc)
            return 0.0, None

        today_start_ist = now_ist().replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            res = await asyncio.to_thread(
                lambda: sb.table("executed_trades")
                .select("pnl, status")
                .gte("executed_at", today_start_ist.isoformat())
                .execute()
            )
        except Exception as exc:
            logger.warning("Failed to query daily realized PnL: %s", exc)
            return 0.0, f"Failed to verify daily realized PnL: {exc}"

        total_pnl = 0.0
        for row in res.data or []:
            if not isinstance(row, dict):
                continue
            status = row.get("status")
            if status in ("CANCELLED", "FAILED"):
                continue
            try:
                total_pnl += float(row.get("pnl") or 0.0)
            except (TypeError, ValueError):
                continue
        return total_pnl, None

    async def _run_risk_manager(
        self, trigger: ScannerTrigger, tech: TechnicalPrediction
    ) -> RiskAssessment:
        """Pure deterministic risk, geometry, RR, daily loss, and position-size checks."""
        max_daily_loss = abs(float(getattr(self.settings, "max_daily_loss", 1500.0)))
        daily_realized_pnl, pnl_err = await self._fetch_daily_realized_pnl()
        if pnl_err is not None:
            return self._reject_risk(pnl_err)

        if daily_realized_pnl <= -max_daily_loss:
            return self._reject_risk(
                f"Daily loss limit reached (realized PnL {daily_realized_pnl:.2f} <= -{max_daily_loss:.2f})",
                daily_realized_pnl=daily_realized_pnl,
            )

        open_positions = await self.groww_exec.get_open_positions()
        open_positions_count = len(open_positions)
        max_open_positions = int(getattr(self.settings, "max_open_positions", 3))
        if open_positions_count >= max_open_positions:
            return self._reject_risk(
                f"Max open positions reached ({open_positions_count} >= {max_open_positions})",
                daily_realized_pnl=daily_realized_pnl,
                open_positions_count=open_positions_count,
            )

        entry = float(tech.entry_price)
        sl = float(tech.stop_loss)
        target = float(tech.target_price)

        if tech.side == "BUY" and not (sl < entry < target):
            return self._reject_risk(
                f"Invalid BUY price geometry (SL={sl:.2f}, Entry={entry:.2f}, Target={target:.2f})",
                daily_realized_pnl=daily_realized_pnl,
                open_positions_count=open_positions_count,
            )
        if tech.side == "SELL" and not (target < entry < sl):
            return self._reject_risk(
                f"Invalid SELL price geometry (Target={target:.2f}, Entry={entry:.2f}, SL={sl:.2f})",
                daily_realized_pnl=daily_realized_pnl,
                open_positions_count=open_positions_count,
            )

        risk_per_share = abs(entry - sl)
        reward_per_share = abs(target - entry)
        if risk_per_share <= 0.0:
            return self._reject_risk(
                "Zero risk per share (entry equals stop_loss)",
                daily_realized_pnl=daily_realized_pnl,
                open_positions_count=open_positions_count,
            )

        raw_rr = reward_per_share / risk_per_share
        if raw_rr + 1e-9 < MIN_RISK_REWARD:
            return self._reject_risk(
                f"Risk-reward {raw_rr:.2f} below minimum {MIN_RISK_REWARD:.1f}",
                daily_realized_pnl=daily_realized_pnl,
                open_positions_count=open_positions_count,
                risk_reward=raw_rr,
            )

        available_margin = float(await self.groww_exec.get_available_margin())
        risk_per_trade_pct = float(getattr(self.settings, "risk_per_trade_pct", 1.0))
        max_capital_per_trade = float(
            getattr(self.settings, "max_capital_per_trade", 10000.0)
        )

        max_risk_budget = min(
            available_margin * (risk_per_trade_pct / 100.0),
            max_daily_loss,
        )
        qty_by_risk = int(max_risk_budget // risk_per_share)
        qty_by_cap = int(min(max_capital_per_trade, available_margin) // entry)
        qty = min(qty_by_risk, qty_by_cap)

        if qty < 1:
            return self._reject_risk(
                (
                    f"Calculated quantity < 1 (qty_by_risk={qty_by_risk}, "
                    f"qty_by_cap={qty_by_cap}, margin={available_margin:.2f}, "
                    f"risk_budget={max_risk_budget:.2f}, risk_per_share={risk_per_share:.2f})"
                ),
                daily_realized_pnl=daily_realized_pnl,
                open_positions_count=open_positions_count,
                available_margin=available_margin,
                risk_reward=raw_rr,
            )

        return RiskAssessment(
            approved=True,
            quantity=qty,
            capital_required=round(qty * entry, 2),
            risk_amount=round(qty * risk_per_share, 2),
            risk_reward=round(raw_rr, 2),
            available_margin=round(available_margin, 2),
            open_positions_count=open_positions_count,
            daily_realized_pnl=round(daily_realized_pnl, 2),
            rejection_reason=None,
        )

    async def evaluate_trigger(
        self, trigger: ScannerTrigger
    ) -> TradeProposalRecord | None:
        """Run AI agents + Risk Manager and persist approved proposal in Supabase."""
        tech, news = await asyncio.gather(
            self._run_technical_agent(trigger),
            self._run_news_agent(trigger),
        )

        if not tech.approved:
            logger.info(
                "Proposal rejected by Technical Agent for %s: %s",
                trigger.symbol,
                tech.summary,
            )
            return None

        if not news.approved:
            logger.info(
                "Proposal rejected by News Agent for %s (flag=%s): %s",
                trigger.symbol,
                news.risk_flag,
                news.summary,
            )
            return None

        risk = await self._run_risk_manager(trigger, tech)
        if not risk.approved:
            logger.info(
                "Proposal rejected by Risk Manager for %s: %s",
                trigger.symbol,
                risk.rejection_reason,
            )
            return None

        reasoning = AgentReasoning(
            scanner=trigger,
            technical=tech,
            news=news,
            risk=risk,
        )
        ttl_seconds = int(getattr(self.settings, "proposal_ttl_seconds", 60))
        expires_at = now_utc() + timedelta(seconds=ttl_seconds)

        insert_row = {
            "symbol": trigger.symbol,
            "isin": trigger.isin,
            "upstox_key": trigger.upstox_key,
            "groww_symbol": trigger.groww_symbol,
            "side": tech.side,
            "quantity": risk.quantity,
            "entry_price": round(float(tech.entry_price), 2),
            "stop_loss": round(float(tech.stop_loss), 2),
            "target_price": round(float(tech.target_price), 2),
            "risk_reward": risk.risk_reward,
            "status": "PENDING_APPROVAL",
            "agent_reasoning": reasoning.model_dump(mode="json"),
            "expires_at": expires_at.isoformat(),
        }

        try:
            sb = self._get_supabase()
            res = await asyncio.to_thread(
                lambda: sb.table("trade_proposals").insert(insert_row).execute()
            )
        except Exception as exc:
            logger.error(
                "Failed to insert trade proposal for %s into Supabase: %s",
                trigger.symbol,
                exc,
            )
            return None

        data = res.data or []
        if data and isinstance(data[0], dict):
            row_payload = {**insert_row, **data[0]}
        else:
            row_payload = {
                **insert_row,
                "id": str(uuid4()),
                "created_at": now_utc(),
            }

        proposal = TradeProposalRecord.model_validate(row_payload)
        logger.info(
            "Trade proposal %s created for %s (%s qty=%d entry=%.2f sl=%.2f target=%.2f RR=%.2f)",
            proposal.id,
            proposal.symbol,
            proposal.side,
            proposal.quantity,
            proposal.entry_price,
            proposal.stop_loss,
            proposal.target_price,
            proposal.risk_reward,
        )
        return proposal
