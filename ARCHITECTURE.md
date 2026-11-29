# Multi-Agent Trading System — Architecture & Contracts

> Canonical architecture spec for the `trading-agent` monorepo. All backend agents and the Next.js PWA dashboard implement against the contracts defined in this document and [`supabase/schema.sql`](./supabase/schema.sql).

---

## 1. System Overview & Data Flow

```text
[Upstox Market Data WS v3] ──► [VPS Backend: FastAPI + APScheduler (24/7, Static IP)] ──► [Supabase DB + Realtime] ──► [Vercel Next.js PWA]
                                      │                                  ▲                                                    │
                                      │ (Quant Filter -> Gemini 2.5 AI   │ (1-Click Approve / Reject via Next.js API Proxy) ──┘
                                      │  + Deterministic Risk Manager)   │
                                      ▼                                  │
                               [Telegram Bot Alert] ─────────────────────┘
                                      │
                                      ▼ (Pre-trade Slippage & Expiry Guards)
                               [Groww API (TOTP + Limit + OCO/GTT)]
```

### Daily Market Lifecycle (`Asia/Kolkata`, Mon–Fri)

| Time (IST) | Job / Component | Behavior |
| :--- | :--- | :--- |
| **08:45 AM** | `scheduler.py` + `broker/*` | Step 0: NSE Holiday/Weekend check. Step 1: Sync Upstox NSE JSON & Groww CSV by ISIN (`watchlist`), refresh Groww TOTP, pre-cache 200-day daily indicators (`ADR%`, `ADR pts`, `ATR(14)`, `5/10/20/50/150/200 DMAs`, `52W High`, `RSI(2)`, Nifty `20/50 EMA`). Step 2: Broker-Wins reconciliation + Deposit/Withdrawal 2% variance detector (pauses `system_state` + alerts Telegram). |
| **09:15 AM** | `upstox_feed.py` + `engine` | Open Upstox WebSocket v3 for active `watchlist` keys + `NSE_INDEX|Nifty 50`; record `09:15–09:30` ORH/ORL & RVOL; run 4-Gate pipeline (`Gate 1: TradeClassifier` → `Gate 2: Quant + Gemini 3.5 Flash` → `Gate 3: AntiLossGuard` → `Gate 4: Approval`). |
| **09:25–15:20** | `scheduler.py` | Every 1 min: check **Breakeven Lock** (`+1.5R` MIS / `+5%` CNC) and **90-min Intraday Time Stop**. |
| **03:05 PM** | `scheduler.py` + `groww_exec.py` | Force square-off all open `MIS` (`INTRADAY`) positions before Groww's auto square-off penalty. |
| **03:30 PM** | `scheduler.py` | Close Upstox WS, expire lingering `PENDING_APPROVAL` rows, check 10-day Swing time stops (`< +3%`), snapshot `last_close_equity` & `peak_equity` to `system_state`, and alert Telegram EOD summary. |

---

## 2. Directory & Agent Ownership Boundaries

| Agent / Tier | Owned Paths | Responsibility |
| :--- | :--- | :--- |
| **Agent 1 (Top Model / Architect)** | `ARCHITECTURE.md`, `supabase/schema.sql`, `backend/Dockerfile`, `backend/docker-compose.yml`, `backend/requirements.txt`, `backend/.env.example`, `.gitignore`, `backend/app/models.py`, `backend/app/db.py` | Shared schemas, database DDL/RLS/Realtime, Docker & environment specs, shared Pydantic contracts. |
| **Agent 2 (Broker & Data)** | `backend/app/broker/*`, `backend/app/scheduler.py` | ISIN mapper, Upstox WS v3 + REST historical/LTP client + candle deque builder, Groww TOTP & order/OCO execution, APScheduler cron jobs. |
| **Agent 3 (Quant & AI)** | `backend/app/engine/*` | Deterministic `pandas-ta-classic` quant scanner with 15-min cooldown + async multi-agent pipeline (`google-genai` `gemini-3.5-flash` + Python Risk Manager). |
| **Agent 4 (Backend & Telegram)** | `backend/app/config.py`, `backend/app/main.py`, `backend/app/notify/*` | Settings loader, FastAPI lifespan + Bearer-authenticated approval endpoints, slippage/expiry/atomic guards, Telegram Bot cards & callbacks. |
| **Agent 5 (Frontend PWA)** | `dashboard/*` | Dark-mode Next.js App Router PWA, `manifest.json`, Supabase Realtime subscriptions, `/`, `/watchlist`, `/logs`, server-side API proxy for approval calls. |

---

## 3. FastAPI Endpoints Contract

All `POST /api/proposals/*` endpoints require header:
`Authorization: Bearer <API_BEARER_TOKEN>`

### `GET /api/health`
* **Auth:** Public (used by Docker `HEALTHCHECK` and uptime monitors).
* **Response (`200 OK`):**
```json
{
  "status": "ok",
  "paper_trading": true,
  "market_session_active": false,
  "websocket_connected": false,
  "scheduler_running": true,
  "groww_authenticated": true,
  "active_watchlist_count": 12,
  "timestamp_ist": "2026-11-29T16:15:00+05:30"
}
```

### `POST /api/proposals/{proposal_id}/approve`
* **Auth:** Bearer token required (`401` if missing/invalid).
* **Request Body (optional):**
```json
{
  "decided_via": "DASHBOARD"
}
```
(`decided_via` enum: `"TELEGRAM" | "DASHBOARD" | "API"`, default `"API"`).
* **Execution Guardrails (in strict order):**
  1. **Atomic Lock:** Conditionally transition `trade_proposals` row from `status = 'PENDING_APPROVAL'` to `'EXECUTING'` (`404` if missing, `409` if already `APPROVED`/`REJECTED`/`EXPIRED`/`EXECUTING`).
  2. **Expiry Check:** Verify `now_utc() < expires_at`; if expired, set `status = 'EXPIRED'`, `decided_via = 'API'`, return `410 Gone`.
  3. **Live Slippage Guard:** Fetch live LTP via `upstox_feed.get_ltp(upstox_key)`. Compute `abs(live_ltp - entry_price) / entry_price * 100`. If `slippage_pct > MAX_SLIPPAGE_PCT`, set `status = 'FAILED'` with `rejection_reason` and return `409 Conflict`.
  4. **Order Execution:** Call `groww_exec.execute_order(proposal, live_ltp)`. On success, update `trade_proposals.status = 'APPROVED'`, `decided_at = now()`, insert row in `executed_trades` (`is_paper_trade = PAPER_TRADING`), and return `200 OK`. On broker error, set `trade_proposals.status = 'FAILED'` and return `502 Bad Gateway`.
* **Response (`200 OK`):**
```json
{
  "proposal_id": "uuid",
  "status": "APPROVED",
  "message": "Paper order executed at 2450.50",
  "executed_trade_id": "uuid",
  "groww_order_id": "PAPER-20261129-ABC123",
  "is_paper_trade": true,
  "slippage_pct": 0.04
}
```

### `POST /api/proposals/{proposal_id}/reject`
* **Auth:** Bearer token required.
* **Request Body (optional):**
```json
{
  "decided_via": "DASHBOARD",
  "reason": "Manual user rejection"
}
```
* **Behavior:** Atomically transition `PENDING_APPROVAL` → `REJECTED`, set `decided_at`, `decided_via`, `rejection_reason`.
* **Response (`200 OK`):**
```json
{
  "proposal_id": "uuid",
  "status": "REJECTED",
  "message": "Proposal rejected",
  "executed_trade_id": null,
  "groww_order_id": null,
  "is_paper_trade": null,
  "slippage_pct": null
}
```

---

## 4. `agent_reasoning` JSONB Structure (`trade_proposals.agent_reasoning`)

Matches `AgentReasoning` in [`backend/app/models.py`](./backend/app/models.py):

```json
{
  "scanner": {
    "symbol": "RELIANCE",
    "isin": "INE002A01018",
    "upstox_key": "NSE_EQ|INE002A01018",
    "groww_symbol": "NSE-RELIANCE",
    "side_bias": "BUY",
    "trigger_price": 1298.5,
    "vwap": 1291.2,
    "ema_9": 1295.4,
    "ema_21": 1292.1,
    "rsi_14": 64.2,
    "volume": 84200,
    "volume_ma_20": 31500.0,
    "volume_ratio": 2.67,
    "triggered_at": "2026-11-29T10:15:00+05:30",
    "reasons": [
      "Close above VWAP (1298.50 > 1291.20)",
      "EMA9 > EMA21 bullish alignment",
      "Volume spike 2.67x 20-period MA",
      "RSI(14)=64.2 in momentum zone"
    ]
  },
  "technical": {
    "approved": true,
    "side": "BUY",
    "confidence": 0.82,
    "entry_price": 1298.5,
    "stop_loss": 1288.0,
    "target_price": 1321.0,
    "nifty_trend": "BULLISH",
    "setup_quality": "CLEAN_BREAKOUT",
    "summary": "5m and 15m structures show higher lows above VWAP with Nifty 50 trending positive.",
    "support_level": 1288.0,
    "resistance_level": 1322.0
  },
  "news": {
    "approved": true,
    "sentiment": "NEUTRAL",
    "risk_flag": "NONE",
    "headlines": [
      "Reliance Retail expands store footprint in Q3"
    ],
    "summary": "No adverse regulatory announcements or imminent earnings shock detected."
  },
  "risk": {
    "approved": true,
    "quantity": 7,
    "capital_required": 9089.5,
    "risk_amount": 73.5,
    "risk_reward": 2.14,
    "available_margin": 45000.0,
    "open_positions_count": 1,
    "daily_realized_pnl": 0.0,
    "rejection_reason": null
  }
}
```

---

## 5. Cross-Module Interfaces (Python)

* **`backend/app/broker/symbol_sync.py`**
  * `async def sync_watchlist_symbols() -> dict[str, int]` — syncs active `watchlist` rows by ISIN against Upstox (`NSE.json.gz`) and Groww (`instrument.csv`).
* **`backend/app/broker/upstox_feed.py`**
  * Class `UpstoxFeedManager`:
    * `register_candle_callback(cb: Callable[[str, Candle], Awaitable[None]]) -> None`
    * `async def start(instrument_keys: list[str]) -> None`
    * `async def stop() -> None`
    * `def get_candles(upstox_key: str, interval: Literal["1m", "5m"] = "1m", limit: int = 100) -> list[Candle]`
    * `async def fetch_historical_candles(upstox_key: str, interval: Literal["1minute", "5minute", "15minute", "day"] = "5minute", count: int = 30) -> list[Candle]`
    * `async def get_ltp(upstox_key: str) -> float`
    * Property `is_connected: bool`
* **`backend/app/broker/groww_exec.py`**
  * Class `GrowwExecutor`:
    * `async def refresh_session() -> bool`
    * `async def get_available_margin() -> float`
    * `async def get_open_positions() -> list[dict[str, Any]]`
    * `async def execute_order(proposal: TradeProposalRecord, live_ltp: float) -> ExecutionResult`
    * Property `is_authenticated: bool`
* **`backend/app/engine/quant_scanner.py`**
  * Class `QuantScanner`:
    * `async def on_candle_closed(upstox_key: str, candle: Candle) -> ScannerTrigger | None`
* **`backend/app/engine/agents.py`**
  * Class `MultiAgentPipeline`:
    * `async def evaluate_trigger(trigger: ScannerTrigger) -> TradeProposalRecord | None`
* **`backend/app/notify/telegram_bot.py`**
  * Class `TelegramNotifier`:
    * `async def start(approval_handler: Callable[..., Awaitable[ProposalActionResponse]]) -> None`
    * `async def stop() -> None`
    * `async def send_trade_proposal(proposal: TradeProposalRecord) -> None`
    * `async def send_status_message(text: str) -> None`

---

## 6. Dashboard Security & Vercel Env Contract

The Next.js PWA (`dashboard/`) uses:
* **Public Client Env Vars (Supabase Realtime + Watchlist reads/toggles):**
  * `NEXT_PUBLIC_SUPABASE_URL`
  * `NEXT_PUBLIC_SUPABASE_ANON_KEY`
  * `NEXT_PUBLIC_BACKEND_URL` (optional fallback if server proxy `BACKEND_API_URL` is omitted)
* **Server-Only Vercel Env Vars (used inside `dashboard/app/api/proposals/[id]/{approve,reject}/route.ts` so the backend Bearer token is never exposed to browsers):**
  * `BACKEND_API_URL` (defaults to `NEXT_PUBLIC_BACKEND_URL`)
  * `BACKEND_API_TOKEN` (matches `API_BEARER_TOKEN` on the FastAPI VPS)

---

## 7. Shared `Settings` Contract (`backend/app/config.py`)

All modules receive `settings: Settings` (or call `get_settings()`). `pydantic-settings` reads environment variables case-insensitively (`case_sensitive=False`):

```python
class Settings(BaseSettings):
    paper_trading: bool = True
    host: str = "0.0.0.0"
    port: int = 8000
    api_bearer_token: str = "change_me"
    cors_origins: str = "http://localhost:3000"

    upstox_analytics_token: str = ""
    groww_api_key: str = ""
    groww_api_secret: str = ""
    groww_totp_secret: str = ""

    supabase_url: str = ""
    supabase_service_key: str = ""

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash"

    telegram_bot_token: str = ""
    telegram_allowed_user_id: int = 0

    total_capital: float = 2000.0
    max_cnc_capital: float = 1900.0
    max_mis_capital: float = 3800.0
    max_capital_per_trade: float = 3800.0
    max_risk_per_trade: float = 60.0
    max_daily_loss: float = 100.0
    max_open_positions: int = 1
    scaling_equity_threshold: float = 10000.0
    max_slippage_pct: float = 0.3
    risk_per_trade_pct: float = 3.0
    min_stock_price: float = 100.0
    max_stock_price: float = 1850.0
    min_avg_daily_volume: int = 500000
    cnc_round_trip_fee: float = 39.70
    mis_round_trip_fee: float = 13.20
    max_fee_to_profit_ratio: float = 0.20
    drawdown_pause_pct: float = 15.0
    equity_variance_pause_pct: float = 2.0

    proposal_ttl_seconds: int = 60
    cooldown_minutes: int = 15
```

