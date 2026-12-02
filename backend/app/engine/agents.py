"""Multi-agent AI evaluation pipeline (Technical + News + Deterministic Gate 3 AntiLossGuard)."""

from __future__ import annotations

import asyncio
import logging
import xml.etree.ElementTree as ET
from collections import deque
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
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
from app.engine.anti_loss import AntiLossGuard, RiskConfig, TradeType
from app.engine.regime import (
    RegimeAssessment,
    compute_smoothed_breadth,
    evaluate_market_regime,
)
from app.models import (
    AgentReasoning,
    Candle,
    Gate3RejectionRecord,
    NewsSentimentResult,
    ProductTypeStr,
    RiskAssessment,
    ScannerTrigger,
    SystemStateRecord,
    TechnicalPrediction,
    TradeProposalRecord,
)

logger = logging.getLogger(__name__)

_ModelT = TypeVar("_ModelT", bound=BaseModel)

GOOGLE_NEWS_RSS_URL = (
    "https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en"
)
MIN_TARGET_DISTANCE_PCT = 0.01  # Bans < 1% scalps per RULEBOOK.md
RSS_LOOKBACK_DAYS = 7
_DAILY_GATE_COUNT_KEYS = (
    "triggers_evaluated",
    "safety_rejected",
    "regime_rejected",
    "technical_rejected",
    "news_rejected",
    "risk_rejected",
    "proposals_created",
)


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

    raise ValueError(
        f"Unable to parse structured {schema_cls.__name__} from Gemini response."
    )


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


def _merge_recent_1m_candles(
    historical_1m: list[Candle], live_1m: list[Candle], limit: int = 10
) -> list[Candle]:
    """Merge historical and live 1m candles without duplicates, keeping latest ``limit``."""
    by_ts = {c.timestamp: c for c in historical_1m}
    for candle in live_1m:
        by_ts[candle.timestamp] = candle
    if not by_ts:
        return []
    ordered = sorted(by_ts.values(), key=lambda c: c.timestamp)
    return ordered[-limit:]


def _format_daily_levels(daily_stats: Any | None) -> str:
    """Format Weekly AVWAP, PDH, PDL, and CPR from DailyStockStats if available."""
    if daily_stats is None:
        return ""

    parts: list[str] = []
    pdh = float(getattr(daily_stats, "pdh", 0.0) or 0.0)
    pdl = float(getattr(daily_stats, "pdl", 0.0) or 0.0)
    if pdh > 0.0 or pdl > 0.0:
        parts.append(f"PDH={pdh:.2f}, PDL={pdl:.2f}")

    cpr_pivot = float(getattr(daily_stats, "cpr_pivot", 0.0) or 0.0)
    if cpr_pivot > 0.0:
        cpr_bc = float(getattr(daily_stats, "cpr_bc", 0.0) or 0.0)
        cpr_tc = float(getattr(daily_stats, "cpr_tc", 0.0) or 0.0)
        cpr_w = float(getattr(daily_stats, "cpr_width_pct", 0.0) or 0.0)
        parts.append(
            f"CPR(BC={cpr_bc:.2f}, Pivot={cpr_pivot:.2f}, TC={cpr_tc:.2f}, Width={cpr_w:.2f}%)"
        )

    weekly_avwap = float(getattr(daily_stats, "weekly_avwap", 0.0) or 0.0)
    if weekly_avwap > 0.0:
        parts.append(f"Weekly AVWAP={weekly_avwap:.2f}")

    return f"- Daily Levels: {' | '.join(parts)}\n" if parts else ""


class MultiAgentPipeline:
    """Coordinates Technical AI, News AI, and deterministic Gate 3 AntiLossGuard checks."""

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
        self._recent_rejections: deque[Gate3RejectionRecord] = deque(maxlen=50)
        self._gate_counts_date = now_ist().date()
        self._daily_gate_counts: dict[str, int] = {
            key: 0 for key in _DAILY_GATE_COUNT_KEYS
        }

    def _ensure_daily_gate_counts_current(self) -> None:
        """Reset daily stage counters when the IST trading date rolls over."""
        today_ist = now_ist().date()
        if today_ist != self._gate_counts_date:
            self._gate_counts_date = today_ist
            self._daily_gate_counts = {key: 0 for key in _DAILY_GATE_COUNT_KEYS}

    def _increment_gate_count(self, key: str) -> None:
        """Increment a daily stage counter after checking IST date rollover."""
        self._ensure_daily_gate_counts_current()
        self._daily_gate_counts[key] = self._daily_gate_counts.get(key, 0) + 1

    def get_daily_gate_counts(self) -> dict[str, int]:
        """Return a copy of today's IST gate evaluation and rejection counters."""
        self._ensure_daily_gate_counts_current()
        return dict(self._daily_gate_counts)

    def _record_rejection(
        self, trigger: ScannerTrigger, stage: str, reason: str
    ) -> None:
        """Store recent Gate 3 / operational rejection in memory for radar visibility."""
        self._recent_rejections.appendleft(
            Gate3RejectionRecord(
                symbol=trigger.symbol,
                trade_type=trigger.trade_type,
                strategy_name=trigger.strategy_name,
                stage=stage,
                reason=reason[:220],
                rejected_at=now_utc(),
            )
        )

    def get_recent_rejections(self, limit: int = 10) -> list[Gate3RejectionRecord]:
        """Return up to ``limit`` most recent in-memory Gate 3 rejections."""
        if limit <= 0:
            return []
        return list(self._recent_rejections)[:limit]

    def _evaluate_current_regime(self) -> RegimeAssessment:
        """Compute current 4-tier market regime from cached Upstox Nifty, VIX, and breadth."""
        nifty_close, ema_20, ema_50, ema_200 = self.upstox_feed.get_nifty_ema_levels()
        india_vix = self.upstox_feed.get_india_vix()
        breadth_50, breadth_200 = compute_smoothed_breadth(
            self.upstox_feed.get_daily_candles_map()
        )
        return evaluate_market_regime(
            nifty_close=nifty_close,
            nifty_ema_20=ema_20,
            nifty_ema_50=ema_50,
            nifty_ema_200=ema_200,
            india_vix=india_vix,
            breadth_50dma_pct=breadth_50,
            breadth_200dma_pct=breadth_200,
        )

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
            dict.fromkeys(
                [
                    primary_model,
                    "gemini-3.5-flash",
                    "gemini-3.5-flash-lite",
                    "gemini-3-flash-preview",
                    "gemini-flash-latest",
                ]
            )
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
                response = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=model,
                        contents=prompt,
                        config=config,
                    ),
                    timeout=25.0,
                )
                return _parse_structured_response(response, schema_cls)
            except Exception as exc:
                last_exc = exc
                err_str = str(exc)
                is_retryable = isinstance(exc, TimeoutError) or any(
                    code in err_str
                    for code in (
                        "404",
                        "429",
                        "503",
                        "NOT_FOUND",
                        "UNAVAILABLE",
                        "RESOURCE_EXHAUSTED",
                    )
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

    async def _has_duplicate_active_order(self, symbol: str) -> bool:
        """Check Supabase for any pending/executing proposal or open trade on ``symbol``."""
        try:
            sb = self._get_supabase()
        except RuntimeError as exc:
            logger.debug("Supabase unavailable for duplicate order check: %s", exc)
            return False

        try:
            proposals_res = await asyncio.to_thread(
                lambda: sb.table("trade_proposals")
                .select("id, status")
                .eq("symbol", symbol)
                .execute()
            )
            for row in proposals_res.data or []:
                if isinstance(row, dict) and row.get("status") in (
                    "PENDING_APPROVAL",
                    "EXECUTING",
                ):
                    return True

            trades_res = await asyncio.to_thread(
                lambda: sb.table("executed_trades")
                .select("id, status")
                .eq("symbol", symbol)
                .eq("status", "OPEN")
                .execute()
            )
            for row in trades_res.data or []:
                if isinstance(row, dict) and row.get("status") == "OPEN":
                    return True
        except Exception as exc:
            logger.warning(
                "Duplicate order check failed for %s; failing closed: %s",
                symbol,
                exc,
            )
            return True

        return False

    async def _freeze_watchlist_stock(
        self, trigger: ScannerTrigger, reason: str
    ) -> None:
        """Freeze a watchlist stock in Supabase when a corporate action is detected."""
        try:
            sb = self._get_supabase()
            freeze_date = now_ist().date().isoformat()
            clean_reason = reason.strip()
            if not clean_reason.startswith("CORP_ACTION_FREEZE"):
                clean_reason = f"CORP_ACTION_FREEZE {freeze_date}: {clean_reason}"
            clean_reason = clean_reason[:250]
            await asyncio.to_thread(
                lambda: sb.table("watchlist")
                .update({"is_frozen": True, "freeze_reason": clean_reason})
                .eq("symbol", trigger.symbol)
                .execute()
            )
            logger.warning(
                "Frozen watchlist stock %s due to corporate action: %s",
                trigger.symbol,
                clean_reason,
            )
        except Exception as exc:
            logger.warning(
                "Failed to freeze watchlist stock %s in Supabase: %s",
                trigger.symbol,
                exc,
            )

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
            strategy_name=trigger.strategy_name,
            is_episodic_pivot=trigger.is_episodic_pivot,
            confidence=0.0,
            entry_price=round(entry, 2),
            stop_loss=sl,
            target_price=target,
            nifty_trend="SIDEWAYS",
            setup_quality="WEAK",
            summary=reason,
        )

    async def _run_technical_agent(
        self,
        trigger: ScannerTrigger,
        *,
        regime: RegimeAssessment | None = None,
        system_state: SystemStateRecord | None = None,
    ) -> TechnicalPrediction:
        """Analyze multi-timeframe price action and RULEBOOK constraints via Gemini."""
        stock_1m_hist, stock_5m, stock_15m, stock_day, nifty_5m, nifty_15m = (
            await asyncio.gather(
                self._safe_fetch_historical(trigger.upstox_key, "1minute", 10),
                self._safe_fetch_historical(trigger.upstox_key, "5minute", 30),
                self._safe_fetch_historical(trigger.upstox_key, "15minute", 30),
                self._safe_fetch_historical(trigger.upstox_key, "day", 20),
                self._safe_fetch_historical(NIFTY_50_KEY, "5minute", 20),
                self._safe_fetch_historical(NIFTY_50_KEY, "15minute", 20),
            )
        )

        live_1m = self.upstox_feed.get_candles(trigger.upstox_key, "1m", 10)
        stock_1m = _merge_recent_1m_candles(stock_1m_hist, live_1m, limit=10)

        if not stock_5m:
            stock_5m = self.upstox_feed.get_candles(trigger.upstox_key, "5m", 30)
        if not stock_5m:
            stock_5m = self.upstox_feed.get_candles(trigger.upstox_key, "1m", 30)

        if not nifty_5m:
            nifty_5m = self.upstox_feed.get_candles(NIFTY_50_KEY, "5m", 20)
        if not nifty_5m:
            nifty_5m = self.upstox_feed.get_candles(NIFTY_50_KEY, "1m", 20)

        equity = (
            float(system_state.account_equity)
            if system_state is not None
            else float(getattr(self.settings, "total_capital", 2000.0))
        )
        risk_cfg = RiskConfig.from_settings(
            self.settings, current_equity=equity, use_dynamic_fees=True
        )
        guard = AntiLossGuard(risk_cfg)
        active_regime = regime or self._evaluate_current_regime()
        trade_type_enum = TradeType(trigger.trade_type)
        is_swing = trade_type_enum == TradeType.SWING
        max_fee_ratio = float(getattr(self.settings, "max_fee_to_profit_ratio", 0.20))

        est_cap, est_risk = guard.resolve_throttled_limits(
            trade_type_enum, active_regime.size_throttle
        )
        price_ref = max(float(trigger.trigger_price), 1.0)
        est_qty = max(1, int(est_cap // price_ref)) if est_cap > 0.0 else 0
        est_order_value = est_qty * max(float(trigger.trigger_price), 0.0)
        est_fee = guard.fee_for_trade(
            trade_type_enum, order_value=est_order_value, num_exits=1
        )
        if risk_cfg.use_dynamic_fees and est_cap > 0.0 and est_order_value > 0.0:
            fee_capped_qty = min(
                est_qty, int(max(0.0, est_cap - est_fee) // price_ref)
            )
            if fee_capped_qty >= 1 and fee_capped_qty != est_qty:
                est_qty = fee_capped_qty
                est_order_value = est_qty * float(trigger.trigger_price)
                est_fee = guard.fee_for_trade(
                    trade_type_enum, order_value=est_order_value, num_exits=1
                )

        min_gross = est_fee / max_fee_ratio
        min_rr = 2.5 if is_swing else 2.0

        if is_swing:
            target_expectation = (
                f"+11.5% to +15%+ (Min Net R:R {min_rr:.1f} for CNC Swing; gross_profit MUST exceed "
                f"INR {min_gross:.2f} so INR {est_fee:.2f} Groww CNC fee stays < 20%)"
            )
        else:
            target_expectation = (
                f"+2.0% to +2.5%+ (Min Net R:R {min_rr:.1f} for MIS Intraday; gross_profit MUST exceed "
                f"INR {min_gross:.2f} so INR {est_fee:.2f} Groww MIS fee stays < 20%)"
            )
        max_stop_ref = (
            f"<= 1.5 * ATR(14) ({1.5 * trigger.atr_14:.2f} pts)"
            if trigger.is_episodic_pivot and trigger.atr_14 > 0
            else f"<= 1.0 * ADR ({trigger.adr_points:.2f} pts)"
        )
        daily_levels_line = _format_daily_levels(
            self.upstox_feed.get_daily_stats(trigger.upstox_key)
        )

        prompt = (
            "You are an institutional Indian NSE quantitative technical analyst.\n"
            f"Evaluate this {trigger.trade_type} trigger under strict RULEBOOK.md rules:\n"
            f"- Account Tier: {risk_cfg.account_tier} (Equity INR {equity:,.2f}, "
            f"Deployable Cap=INR {est_cap:,.2f}, Est Qty={est_qty}, "
            f"Est Groww Round-Trip Fee=INR {est_fee:.2f}, Max Risk/Trade=INR {est_risk:,.2f}, "
            f"Max Open Positions={risk_cfg.max_open_positions})\n"
            f"- Market Regime: Regime {active_regime.regime} ({active_regime.label}, "
            f"Size Throttle={active_regime.size_throttle:.2f}x, "
            f"Allowed Modes={','.join(active_regime.allowed_modes)})\n"
            f"- Strategy: {trigger.strategy_name} (is_episodic_pivot={trigger.is_episodic_pivot})\n"
            "- Net R:R Formula: Net R:R = (gross_profit - fee) / (price_risk + fee) >= 2.0 (MIS) / 2.5 (CNC), "
            f"where gross_profit = abs(target - entry) * {est_qty} and price_risk = abs(entry - stop_loss) * {est_qty}.\n"
            f"- Target Expectation: {target_expectation}\n"
            f"- Stop-Loss Cap: {max_stop_ref}. NEVER widen stops beyond this cap.\n"
            "- Strategy Nuances:\n"
            "  (1) Institutional VWAP Pullback intentionally triggers on a light pullback followed by resumption — "
            "do NOT reject solely for moderate 1m pullback volume.\n"
            "  (2) For intraday SELL setups during a bullish Nifty day, evaluate stock-specific relative weakness "
            "against VWAP/PDH rather than automatically vetoing all shorts.\n"
            "- BANNED: NEVER propose < 1% target scalps (abs(target - entry) / entry MUST be >= 0.01).\n"
            "- BANNED: NEVER propose parabolic shorting (do not short rising breakout spikes).\n"
            f"- Side Alignment: Returned side MUST match trigger side_bias ({trigger.side_bias}).\n"
            "- Geometry: For BUY, stop_loss < entry_price < target_price. For SELL, target_price < entry_price < stop_loss.\n\n"
            f"TRIGGER:\n"
            f"- Symbol: {trigger.symbol} ({trigger.upstox_key}) | Trade Type: {trigger.trade_type}\n"
            f"- Side Bias: {trigger.side_bias} | Strategy: {trigger.strategy_name}\n"
            f"- Trigger Price: {trigger.trigger_price:.2f} | Gap%: {trigger.gap_pct:.2f}%\n"
            f"- ADR%: {trigger.adr_pct:.2f}% | ADR pts: {trigger.adr_points:.2f} | ATR(14): {trigger.atr_14:.2f}\n"
            f"- ORH: {trigger.orh} | ORL: {trigger.orl}\n"
            f"- VWAP: {trigger.vwap:.2f} | EMA9: {trigger.ema_9:.2f} | EMA21: {trigger.ema_21:.2f}\n"
            f"{daily_levels_line}"
            f"- RSI(14): {trigger.rsi_14:.2f} | Volume Ratio: {trigger.volume_ratio:.2f}x | RVOL: {trigger.rvol:.2f}x\n"
            f"- Reasons: {', '.join(trigger.reasons)}\n\n"
            f"STOCK 1m CANDLES (latest 10):\n{_format_candles_compact(stock_1m, 10)}\n\n"
            f"STOCK 5m CANDLES (latest 30):\n{_format_candles_compact(stock_5m, 30)}\n\n"
            f"STOCK 15m CANDLES (latest 20):\n{_format_candles_compact(stock_15m, 20)}\n\n"
            f"STOCK DAILY CANDLES (latest 15):\n{_format_candles_compact(stock_day, 15)}\n\n"
            f"NIFTY 50 5m CANDLES (latest 20):\n{_format_candles_compact(nifty_5m, 20)}\n\n"
            f"NIFTY 50 15m CANDLES (latest 15):\n{_format_candles_compact(nifty_15m, 15)}\n"
        )

        try:
            tech = await self._generate_structured(prompt, TechnicalPrediction)
        except Exception as exc:
            logger.warning(
                "Technical agent failed closed for %s: %s", trigger.symbol, exc
            )
            return self._fallback_technical_prediction(
                trigger, f"Technical agent failed closed: {exc}"
            )

        updates: dict[str, Any] = {}
        if not tech.strategy_name:
            updates["strategy_name"] = trigger.strategy_name
        if trigger.is_episodic_pivot and not tech.is_episodic_pivot:
            updates["is_episodic_pivot"] = True

        target_dist_pct = (
            abs(float(tech.target_price) - float(tech.entry_price))
            / float(tech.entry_price)
            if tech.entry_price > 0
            else 0.0
        )
        if tech.approved and tech.side != trigger.side_bias:
            updates["approved"] = False
            updates["setup_quality"] = "WEAK"
            updates["summary"] = (
                f"{tech.summary} (Rejected: technical side {tech.side} != trigger side_bias {trigger.side_bias})"
            ).strip()
        elif tech.approved and target_dist_pct < MIN_TARGET_DISTANCE_PCT:
            updates["approved"] = False
            updates["setup_quality"] = "WEAK"
            updates["summary"] = (
                f"{tech.summary} (Rejected: target distance {target_dist_pct * 100:.2f}% < 1.0% scalp banned)"
            ).strip()

        return tech.model_copy(update=updates) if updates else tech

    async def _fetch_stock_headlines(self, symbol: str) -> list[str]:
        """Fetch up to 8 Google News RSS headlines from the last 7 days."""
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

        cutoff = now_utc() - timedelta(days=RSS_LOOKBACK_DAYS)
        headlines: list[str] = []
        for item in root.findall(".//item"):
            title_el = item.find("title")
            if title_el is None or not title_el.text:
                continue
            cleaned = title_el.text.strip()
            if not cleaned:
                continue

            pub_el = item.find("pubDate")
            if pub_el is not None and pub_el.text and pub_el.text.strip():
                try:
                    pub_dt = parsedate_to_datetime(pub_el.text.strip())
                    if pub_dt.tzinfo is None:
                        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                    if pub_dt < cutoff:
                        continue
                except (TypeError, ValueError):
                    pass

            headlines.append(cleaned)
            if len(headlines) >= 8:
                break
        return headlines

    async def _run_news_agent(
        self, trigger: ScannerTrigger
    ) -> NewsSentimentResult:
        """Screen headlines for earnings, corporate actions, regulatory, or adverse risks."""
        headlines = await self._fetch_stock_headlines(trigger.symbol)
        headlines_block = (
            "\n".join(f"- {h}" for h in headlines)
            if headlines
            else "No recent headlines found."
        )

        ep_note = (
            "Note: This setup is an Episodic Pivot (EP) catalyst breakout — "
            "do NOT reject or set risk_flag=EARNINGS_IMMINENT solely due to earnings announcements "
            "unless a corporate action, fraud, regulatory shock, or adverse surprise contradicts the trade.\n"
            if trigger.is_episodic_pivot
            else ""
        )

        prompt = (
            "You are an Indian equity event-risk, corporate-action, and news sentiment analyst.\n"
            f"Evaluate headlines for {trigger.symbol} ({trigger.side_bias} {trigger.trade_type} - {trigger.strategy_name}).\n"
            f"{ep_note}"
            "Extract:\n"
            "1. days_to_earnings (integer days until upcoming quarterly results if mentioned, else null).\n"
            "2. corporate_action_detected=true (and corporate_action_detail) if any split, bonus, merger, demerger, rights issue, or delisting is announced.\n"
            "3. risk_flag as EARNINGS_IMMINENT, ADVERSE_NEWS, or REGULATORY if headlines show imminent earnings, SEBI/regulatory action, fraud, downgrade, or adverse shock.\n"
            "Set approved=false whenever corporate_action_detected=true, risk_flag != NONE, or sentiment strongly contradicts the trade.\n\n"
            f"HEADLINES:\n{headlines_block}\n"
        )

        try:
            result = await self._generate_structured(prompt, NewsSentimentResult)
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

        updates: dict[str, Any] = {}
        if not result.headlines and headlines:
            updates["headlines"] = headlines

        if result.corporate_action_detected:
            reason = (
                result.corporate_action_detail
                or result.summary
                or "Corporate action detected by News Agent"
            )
            await self._freeze_watchlist_stock(trigger, reason)
            updates["approved"] = False
            if result.risk_flag == "NONE":
                updates["risk_flag"] = "ADVERSE_NEWS"
            updates["summary"] = (
                f"{result.summary} (Frozen & rejected: corporate action detected)"
            ).strip()
        elif (
            trigger.trade_type == "SWING"
            and not trigger.is_episodic_pivot
            and result.days_to_earnings is not None
            and result.days_to_earnings <= 3
        ):
            updates["approved"] = False
            updates["risk_flag"] = "EARNINGS_IMMINENT"
            updates["summary"] = (
                f"{result.summary} (Rejected: SWING earnings in {result.days_to_earnings} day(s) <= 3)"
            ).strip()
        elif result.risk_flag != "NONE" and result.approved:
            if not (trigger.is_episodic_pivot and result.risk_flag == "EARNINGS_IMMINENT"):
                updates["approved"] = False
                updates["summary"] = (
                    f"{result.summary} (Rejected due to risk_flag={result.risk_flag})"
                ).strip()

        return result.model_copy(update=updates) if updates else result

    @staticmethod
    def _build_risk_assessment(
        *,
        approved: bool,
        trade_type: TradeType,
        product_type: ProductTypeStr,
        quantity: int,
        entry: float,
        stop_loss: float,
        target: float,
        available_margin: float,
        open_positions_count: int,
        system_state: SystemStateRecord,
        guard: AntiLossGuard,
        rejection_reason: str | None = None,
    ) -> RiskAssessment:
        metrics = guard.compute_metrics(
            trade_type,
            entry=entry,
            stop_loss=stop_loss,
            target=target,
            qty=quantity,
        )
        risk_per_share = abs(entry - stop_loss)
        reward_per_share = abs(target - entry)
        raw_rr = (reward_per_share / risk_per_share) if risk_per_share > 0 else 0.0

        return RiskAssessment(
            approved=approved,
            trade_type=trade_type.value,  # type: ignore[arg-type]
            product_type=product_type,
            quantity=max(0, quantity),
            capital_required=round(max(0, quantity) * entry, 2),
            risk_amount=round(max(0, quantity) * risk_per_share, 2),
            risk_reward=max(0.0, round(raw_rr, 2)),
            estimated_fees=metrics["fee"],
            net_risk_reward=max(0.0, metrics["net_rr"]),
            available_margin=max(0.0, round(available_margin, 2)),
            open_positions_count=max(0, open_positions_count),
            daily_realized_pnl=round(float(system_state.daily_realized_pnl), 2),
            consecutive_losses=max(0, int(system_state.consecutive_losses)),
            rejection_reason=rejection_reason,
        )

    async def _run_risk_manager(
        self,
        trigger: ScannerTrigger,
        tech: TechnicalPrediction,
        system_state: SystemStateRecord | None = None,
        regime: RegimeAssessment | None = None,
    ) -> RiskAssessment:
        """Gate 3 deterministic AntiLossGuard checks with dynamic Groww fees and regime throttle."""
        state = system_state or await self.groww_exec.get_system_state()
        open_positions = await self.groww_exec.get_open_positions()
        open_positions_count = len(open_positions)
        available_margin = float(await self.groww_exec.get_available_margin())

        trade_type_enum = TradeType(trigger.trade_type)
        product_type: ProductTypeStr = (
            "CNC" if trade_type_enum == TradeType.SWING else "MIS"
        )
        risk_cfg = RiskConfig.from_settings(
            self.settings,
            current_equity=float(state.account_equity),
            use_dynamic_fees=True,
        )
        guard = AntiLossGuard(risk_cfg)
        active_regime = regime or self._evaluate_current_regime()

        entry = float(tech.entry_price)
        sl = float(tech.stop_loss)
        target = float(tech.target_price)

        if tech.side == "BUY" and not (sl < entry < target):
            return self._build_risk_assessment(
                approved=False,
                trade_type=trade_type_enum,
                product_type=product_type,
                quantity=0,
                entry=entry,
                stop_loss=sl,
                target=target,
                available_margin=available_margin,
                open_positions_count=open_positions_count,
                system_state=state,
                guard=guard,
                rejection_reason=(
                    f"Invalid BUY price geometry (SL={sl:.2f}, Entry={entry:.2f}, Target={target:.2f})"
                ),
            )

        if tech.side == "SELL" and not (target < entry < sl):
            return self._build_risk_assessment(
                approved=False,
                trade_type=trade_type_enum,
                product_type=product_type,
                quantity=0,
                entry=entry,
                stop_loss=sl,
                target=target,
                available_margin=available_margin,
                open_positions_count=open_positions_count,
                system_state=state,
                guard=guard,
                rejection_reason=(
                    f"Invalid SELL price geometry (Target={target:.2f}, Entry={entry:.2f}, SL={sl:.2f})"
                ),
            )

        is_ep = bool(tech.is_episodic_pivot or trigger.is_episodic_pivot)
        adr_ref = (
            float(trigger.atr_14)
            if is_ep and trigger.atr_14 > 0
            else float(trigger.adr_points)
        )

        is_valid, reason, qty = guard.validate_proposal(
            trade_type_enum,
            entry=entry,
            stop_loss=sl,
            target=target,
            adr_points=adr_ref,
            daily_realized_loss=max(0.0, -float(state.daily_realized_pnl)),
            consecutive_losses=int(state.consecutive_losses),
            open_positions=open_positions_count,
            is_episodic_pivot=is_ep,
            daily_swing_entries=int(state.daily_swing_entries),
            daily_intraday_entries=int(state.daily_intraday_entries),
            peak_equity=float(state.peak_equity),
            current_equity=float(state.account_equity),
            size_throttle=active_regime.size_throttle,
        )

        if not is_valid:
            return self._build_risk_assessment(
                approved=False,
                trade_type=trade_type_enum,
                product_type=product_type,
                quantity=0,
                entry=entry,
                stop_loss=sl,
                target=target,
                available_margin=available_margin,
                open_positions_count=open_positions_count,
                system_state=state,
                guard=guard,
                rejection_reason=reason,
            )

        if (
            not getattr(self.settings, "paper_trading", True)
            and product_type == "CNC"
            and (qty * entry) > available_margin
        ):
            return self._build_risk_assessment(
                approved=False,
                trade_type=trade_type_enum,
                product_type=product_type,
                quantity=0,
                entry=entry,
                stop_loss=sl,
                target=target,
                available_margin=available_margin,
                open_positions_count=open_positions_count,
                system_state=state,
                guard=guard,
                rejection_reason=(
                    f"Insufficient live CNC cash (need ₹{qty * entry:.2f}, available ₹{available_margin:.2f})"
                ),
            )

        return self._build_risk_assessment(
            approved=True,
            trade_type=trade_type_enum,
            product_type=product_type,
            quantity=qty,
            entry=entry,
            stop_loss=sl,
            target=target,
            available_margin=available_margin,
            open_positions_count=open_positions_count,
            system_state=state,
            guard=guard,
            rejection_reason=None,
        )

    async def evaluate_trigger(
        self, trigger: ScannerTrigger
    ) -> TradeProposalRecord | None:
        """Run Operational Safety, AI agents, and Gate 3 Risk Manager; persist proposal."""
        self._increment_gate_count("triggers_evaluated")

        system_state = await self.groww_exec.get_system_state()
        if system_state.trading_mode != "ACTIVE":
            reason = (
                f"System trading_mode={system_state.trading_mode}"
                + (f" ({system_state.paused_reason})" if system_state.paused_reason else "")
            )
            logger.info("Trigger ignored for %s: %s", trigger.symbol, reason)
            self._increment_gate_count("safety_rejected")
            self._record_rejection(trigger, "Operational Safety", reason)
            return None

        if await self._has_duplicate_active_order(trigger.symbol):
            reason = "Duplicate pending proposal or open position exists"
            logger.info("Trigger rejected for %s: %s.", trigger.symbol, reason)
            self._increment_gate_count("safety_rejected")
            self._record_rejection(trigger, "Operational Safety", reason)
            return None

        regime = self._evaluate_current_regime()
        if regime.regime == 4:
            reason = f"Regime 4 Cash Preservation ({'; '.join(regime.reasons) or regime.label})"
            logger.info("Trigger rejected for %s: %s", trigger.symbol, reason)
            self._increment_gate_count("regime_rejected")
            self._record_rejection(trigger, "Market Regime", reason)
            return None

        if trigger.trade_type == "SWING" and "SWING" not in regime.allowed_modes:
            reason = f"Swing blocked in Market Regime {regime.regime} ({regime.label})"
            logger.info("Swing trigger rejected for %s: %s.", trigger.symbol, reason)
            self._increment_gate_count("regime_rejected")
            self._record_rejection(trigger, "Market Regime", reason)
            return None

        tech = await self._run_technical_agent(
            trigger, regime=regime, system_state=system_state
        )
        if not tech.approved:
            logger.info(
                "Proposal rejected by Technical Agent for %s: %s",
                trigger.symbol,
                tech.summary,
            )
            self._increment_gate_count("technical_rejected")
            self._record_rejection(trigger, "Technical AI", tech.summary)
            return None

        news = await self._run_news_agent(trigger)
        if not news.approved:
            logger.info(
                "Proposal rejected by News Agent for %s (flag=%s): %s",
                trigger.symbol,
                news.risk_flag,
                news.summary,
            )
            self._increment_gate_count("news_rejected")
            self._record_rejection(
                trigger,
                f"News AI ({news.risk_flag})",
                news.summary,
            )
            return None

        risk = await self._run_risk_manager(
            trigger, tech, system_state=system_state, regime=regime
        )
        if not risk.approved:
            reason = risk.rejection_reason or "Rejected by AntiLossGuard"
            logger.info(
                "Proposal rejected by Risk Manager for %s: %s",
                trigger.symbol,
                reason,
            )
            self._increment_gate_count("risk_rejected")
            self._record_rejection(trigger, "Risk Manager", reason)
            return None

        reasoning = AgentReasoning(
            scanner=trigger,
            technical=tech,
            news=news,
            risk=risk,
        )
        ttl_seconds = int(getattr(self.settings, "proposal_ttl_seconds", 60))
        expires_at = now_utc() + timedelta(seconds=ttl_seconds)

        strategy_name = tech.strategy_name or trigger.strategy_name
        adr_points = round(
            float(trigger.adr_points if trigger.adr_points > 0 else trigger.atr_14), 2
        )

        insert_row = {
            "symbol": trigger.symbol,
            "isin": trigger.isin,
            "upstox_key": trigger.upstox_key,
            "groww_symbol": trigger.groww_symbol,
            "side": tech.side,
            "trade_type": risk.trade_type,
            "product_type": risk.product_type,
            "strategy_name": strategy_name,
            "quantity": risk.quantity,
            "entry_price": round(float(tech.entry_price), 2),
            "stop_loss": round(float(tech.stop_loss), 2),
            "target_price": round(float(tech.target_price), 2),
            "risk_reward": risk.risk_reward,
            "estimated_fees": risk.estimated_fees,
            "net_risk_reward": risk.net_risk_reward,
            "adr_points": adr_points,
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
        self._increment_gate_count("proposals_created")
        logger.info(
            "Trade proposal %s created for %s (%s %s [%s] qty=%d entry=%.2f sl=%.2f target=%.2f netRR=%.2f)",
            proposal.id,
            proposal.symbol,
            proposal.side,
            proposal.product_type,
            proposal.strategy_name,
            proposal.quantity,
            proposal.entry_price,
            proposal.stop_loss,
            proposal.target_price,
            proposal.net_risk_reward or 0.0,
        )
        return proposal
