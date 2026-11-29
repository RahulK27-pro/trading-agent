-- Multi-Agent Trading System Schema (PostgreSQL / Supabase)
-- Run in Supabase SQL Editor on project setup.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ============================================================================
-- 1. Watchlist: Active NSE equities mapped between Upstox and Groww via ISIN
-- ============================================================================
CREATE TABLE IF NOT EXISTS public.watchlist (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    symbol TEXT NOT NULL,
    company_name TEXT,
    isin TEXT NOT NULL UNIQUE,
    upstox_key TEXT,
    groww_symbol TEXT,
    exchange TEXT NOT NULL DEFAULT 'NSE',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    next_earnings_date DATE,
    is_nifty_200 BOOLEAN NOT NULL DEFAULT TRUE,
    is_asm_gsm BOOLEAN NOT NULL DEFAULT FALSE,
    is_frozen BOOLEAN NOT NULL DEFAULT FALSE,
    freeze_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Additive upgrade for existing databases (no-op on fresh installs)
ALTER TABLE public.watchlist
    ADD COLUMN IF NOT EXISTS next_earnings_date DATE,
    ADD COLUMN IF NOT EXISTS is_nifty_200 BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS is_asm_gsm BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS is_frozen BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS freeze_reason TEXT;

CREATE INDEX IF NOT EXISTS idx_watchlist_active
    ON public.watchlist (is_active)
    WHERE is_active = TRUE;

CREATE INDEX IF NOT EXISTS idx_watchlist_symbol
    ON public.watchlist (symbol);

-- ============================================================================
-- 2. Trade Proposals: Human-in-the-loop approval queue (60s TTL)
-- ============================================================================
CREATE TABLE IF NOT EXISTS public.trade_proposals (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    symbol TEXT NOT NULL,
    isin TEXT,
    upstox_key TEXT,
    groww_symbol TEXT,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    trade_type TEXT NOT NULL DEFAULT 'INTRADAY' CHECK (trade_type IN ('SWING', 'INTRADAY')),
    product_type TEXT NOT NULL DEFAULT 'MIS' CHECK (product_type IN ('CNC', 'MIS')),
    strategy_name TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    entry_price NUMERIC(12, 2) NOT NULL CHECK (entry_price > 0),
    stop_loss NUMERIC(12, 2) NOT NULL CHECK (stop_loss > 0),
    target_price NUMERIC(12, 2) NOT NULL CHECK (target_price > 0),
    risk_reward NUMERIC(6, 2) NOT NULL CHECK (risk_reward >= 0),
    estimated_fees NUMERIC(8, 2) NOT NULL DEFAULT 13.20,
    net_risk_reward NUMERIC(6, 2),
    adr_points NUMERIC(10, 2),
    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL'
        CHECK (status IN ('PENDING_APPROVAL', 'EXECUTING', 'APPROVED', 'REJECTED', 'EXPIRED', 'FAILED')),
    rejection_reason TEXT,
    agent_reasoning JSONB NOT NULL DEFAULT '{}'::jsonb,
    expires_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ,
    decided_via TEXT CHECK (decided_via IN ('TELEGRAM', 'DASHBOARD', 'SCHEDULER', 'API')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Additive upgrade for existing databases (no-op on fresh installs)
ALTER TABLE public.trade_proposals
    ADD COLUMN IF NOT EXISTS trade_type TEXT NOT NULL DEFAULT 'INTRADAY' CHECK (trade_type IN ('SWING', 'INTRADAY')),
    ADD COLUMN IF NOT EXISTS product_type TEXT NOT NULL DEFAULT 'MIS' CHECK (product_type IN ('CNC', 'MIS')),
    ADD COLUMN IF NOT EXISTS strategy_name TEXT,
    ADD COLUMN IF NOT EXISTS estimated_fees NUMERIC(8, 2) NOT NULL DEFAULT 13.20,
    ADD COLUMN IF NOT EXISTS net_risk_reward NUMERIC(6, 2),
    ADD COLUMN IF NOT EXISTS adr_points NUMERIC(10, 2);

CREATE INDEX IF NOT EXISTS idx_trade_proposals_status_expires
    ON public.trade_proposals (status, expires_at DESC);

CREATE INDEX IF NOT EXISTS idx_trade_proposals_created_at
    ON public.trade_proposals (created_at DESC);

-- ============================================================================
-- 3. Executed Trades: Paper & Live execution ledger + PnL tracking
-- ============================================================================
CREATE TABLE IF NOT EXISTS public.executed_trades (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    proposal_id UUID REFERENCES public.trade_proposals(id) ON DELETE SET NULL,
    symbol TEXT NOT NULL,
    groww_symbol TEXT,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    trade_type TEXT NOT NULL DEFAULT 'INTRADAY' CHECK (trade_type IN ('SWING', 'INTRADAY')),
    product_type TEXT NOT NULL DEFAULT 'MIS' CHECK (product_type IN ('CNC', 'MIS')),
    strategy_name TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    entry_price NUMERIC(12, 2) NOT NULL CHECK (entry_price > 0),
    exit_price NUMERIC(12, 2),
    stop_loss NUMERIC(12, 2) NOT NULL CHECK (stop_loss > 0),
    initial_stop_loss NUMERIC(12, 2),
    target_price NUMERIC(12, 2) NOT NULL CHECK (target_price > 0),
    estimated_fees NUMERIC(8, 2) NOT NULL DEFAULT 13.20,
    breakeven_locked BOOLEAN NOT NULL DEFAULT FALSE,
    exit_reason TEXT,
    is_paper_trade BOOLEAN NOT NULL DEFAULT TRUE,
    groww_order_id TEXT,
    gtt_order_id TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'CLOSED', 'CANCELLED', 'FAILED')),
    pnl NUMERIC(12, 2) NOT NULL DEFAULT 0,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    executed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at TIMESTAMPTZ
);

-- Additive upgrade for existing databases (no-op on fresh installs)
ALTER TABLE public.executed_trades
    ADD COLUMN IF NOT EXISTS trade_type TEXT NOT NULL DEFAULT 'INTRADAY' CHECK (trade_type IN ('SWING', 'INTRADAY')),
    ADD COLUMN IF NOT EXISTS product_type TEXT NOT NULL DEFAULT 'MIS' CHECK (product_type IN ('CNC', 'MIS')),
    ADD COLUMN IF NOT EXISTS strategy_name TEXT,
    ADD COLUMN IF NOT EXISTS initial_stop_loss NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS estimated_fees NUMERIC(8, 2) NOT NULL DEFAULT 13.20,
    ADD COLUMN IF NOT EXISTS breakeven_locked BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS exit_reason TEXT;

CREATE INDEX IF NOT EXISTS idx_executed_trades_status
    ON public.executed_trades (status, executed_at DESC);

CREATE INDEX IF NOT EXISTS idx_executed_trades_executed_at
    ON public.executed_trades (executed_at DESC);

CREATE INDEX IF NOT EXISTS idx_executed_trades_proposal_id
    ON public.executed_trades (proposal_id);

-- ============================================================================
-- 4. System State: Persistent Circuit Breakers & Equity Tracking (Singleton)
-- ============================================================================
CREATE TABLE IF NOT EXISTS public.system_state (
    id TEXT PRIMARY KEY DEFAULT 'default',
    trading_mode TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (trading_mode IN ('ACTIVE', 'PAUSED', 'LOCKED_DAILY')),
    paused_reason TEXT,
    account_equity NUMERIC(12, 2) NOT NULL DEFAULT 2000.00,
    peak_equity NUMERIC(12, 2) NOT NULL DEFAULT 2000.00,
    last_close_equity NUMERIC(12, 2) NOT NULL DEFAULT 2000.00,
    daily_realized_pnl NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    consecutive_losses INTEGER NOT NULL DEFAULT 0,
    daily_swing_entries INTEGER NOT NULL DEFAULT 0,
    daily_intraday_entries INTEGER NOT NULL DEFAULT 0,
    last_trading_date DATE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO public.system_state (id)
VALUES ('default')
ON CONFLICT (id) DO NOTHING;

-- ============================================================================
-- 5. Automatic updated_at trigger for watchlist & system_state
-- ============================================================================
CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_watchlist_updated_at ON public.watchlist;
CREATE TRIGGER trg_watchlist_updated_at
    BEFORE UPDATE ON public.watchlist
    FOR EACH ROW
    EXECUTE FUNCTION public.set_updated_at();

DROP TRIGGER IF EXISTS trg_system_state_updated_at ON public.system_state;
CREATE TRIGGER trg_system_state_updated_at
    BEFORE UPDATE ON public.system_state
    FOR EACH ROW
    EXECUTE FUNCTION public.set_updated_at();

-- ============================================================================
-- 6. Row Level Security (RLS)
--    - Backend uses SUPABASE_SERVICE_KEY (bypasses RLS).
--    - Dashboard uses SUPABASE_ANON_KEY: read-only on proposals/trades/system_state,
--      and scoped CRUD on watchlist (tighten to authenticated users if adding Auth).
-- ============================================================================
ALTER TABLE public.watchlist ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.trade_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.executed_trades ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.system_state ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "watchlist_anon_all" ON public.watchlist;
CREATE POLICY "watchlist_anon_all"
    ON public.watchlist
    FOR ALL
    TO anon, authenticated
    USING (true)
    WITH CHECK (true);

DROP POLICY IF EXISTS "trade_proposals_anon_read" ON public.trade_proposals;
CREATE POLICY "trade_proposals_anon_read"
    ON public.trade_proposals
    FOR SELECT
    TO anon, authenticated
    USING (true);

DROP POLICY IF EXISTS "executed_trades_anon_read" ON public.executed_trades;
CREATE POLICY "executed_trades_anon_read"
    ON public.executed_trades
    FOR SELECT
    TO anon, authenticated
    USING (true);

DROP POLICY IF EXISTS "system_state_anon_read" ON public.system_state;
CREATE POLICY "system_state_anon_read"
    ON public.system_state
    FOR SELECT
    TO anon, authenticated
    USING (true);

GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.watchlist TO anon, authenticated, service_role;
GRANT SELECT ON public.trade_proposals TO anon, authenticated;
GRANT ALL ON public.trade_proposals TO service_role;
GRANT SELECT ON public.executed_trades TO anon, authenticated;
GRANT ALL ON public.executed_trades TO service_role;
GRANT SELECT ON public.system_state TO anon, authenticated;
GRANT ALL ON public.system_state TO service_role;

-- ============================================================================
-- 7. Supabase Realtime Publication
-- ============================================================================
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_publication_tables
        WHERE pubname = 'supabase_realtime'
          AND schemaname = 'public'
          AND tablename = 'trade_proposals'
    ) THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE public.trade_proposals;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_publication_tables
        WHERE pubname = 'supabase_realtime'
          AND schemaname = 'public'
          AND tablename = 'executed_trades'
    ) THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE public.executed_trades;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_publication_tables
        WHERE pubname = 'supabase_realtime'
          AND schemaname = 'public'
          AND tablename = 'system_state'
    ) THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE public.system_state;
    END IF;
END $$;
