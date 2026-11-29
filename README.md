# Multi-Agent Trading System (`trading-agent`)

24/7 NSE intraday trading pipeline combining Upstox Market Data WebSockets, a deterministic `pandas-ta-classic` quant scanner, Gemini AI multi-agent verification, human-in-the-loop approval via Telegram & a Vercel Next.js PWA, and Groww execution.

See [`ARCHITECTURE.md`](./ARCHITECTURE.md) for API contracts, JSON schemas, and module boundaries.

---

## Live Cloud Components

* **Dashboard PWA (Vercel):** `https://trading-agent-dashboard-tau.vercel.app` (`Root Directory: dashboard`)
* **Database & Realtime (Supabase):** `nsskoegcygfdfwebzlxc` (`ap-south-1`), schema in [`supabase/schema.sql`](./supabase/schema.sql) and starter watchlist in [`supabase/seed.sql`](./supabase/seed.sql)
* **Backend (`backend/`):** FastAPI + APScheduler (`Asia/Kolkata` Mon–Fri `08:45` / `09:15` / `15:30`) + Telegram Bot (`python-telegram-bot`)

---

## Quick Start

### 1. Local Verification Tests
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -v tests/test_flow.py
```

### 2. Local Development Servers
* **Backend API (`http://127.0.0.1:8000/docs`):**
  ```powershell
  cd backend
  copy .env.example .env
  .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
  ```
* **Dashboard (`http://localhost:3000`):**
  ```powershell
  cd dashboard
  copy .env.example .env.local
  npm install && npm run dev
  ```

### 3. Production Cloud VPS (24/7 + Static IP for Groww)
```bash
git clone https://github.com/RahulK27-pro/trading-agent.git
cd trading-agent/backend
cp .env.example .env
# Fill UPSTOX_ANALYTICS_TOKEN, GROWW_*, SUPABASE_*, GEMINI_API_KEY, TELEGRAM_*, API_BEARER_TOKEN
# Keep PAPER_TRADING=True for 2 weeks before enabling live Groww orders
docker compose up -d --build
```
Then set `BACKEND_API_URL=http://<VPS_STATIC_IP>:8000` and `NEXT_PUBLIC_BACKEND_URL=http://<VPS_STATIC_IP>:8000` in Vercel project settings and redeploy.
