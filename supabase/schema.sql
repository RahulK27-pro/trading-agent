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
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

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
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    entry_price NUMERIC(12, 2) NOT NULL CHECK (entry_price > 0),
    stop_loss NUMERIC(12, 2) NOT NULL CHECK (stop_loss > 0),
    target_price NUMERIC(12, 2) NOT NULL CHECK (target_price > 0),
    risk_reward NUMERIC(6, 2) NOT NULL CHECK (risk_reward >= 0),
    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL'
        CHECK (status IN ('PENDING_APPROVAL', 'EXECUTING', 'APPROVED', 'REJECTED', 'EXPIRED', 'FAILED')),
    rejection_reason TEXT,
    agent_reasoning JSONB NOT NULL DEFAULT '{}'::jsonb,
    expires_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ,
    decided_via TEXT CHECK (decided_via IN ('TELEGRAM', 'DASHBOARD', 'SCHEDULER', 'API')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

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
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    entry_price NUMERIC(12, 2) NOT NULL CHECK (entry_price > 0),
    exit_price NUMERIC(12, 2),
    stop_loss NUMERIC(12, 2) NOT NULL CHECK (stop_loss > 0),
    target_price NUMERIC(12, 2) NOT NULL CHECK (target_price > 0),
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

CREATE INDEX IF NOT EXISTS idx_executed_trades_status
    ON public.executed_trades (status, executed_at DESC);

CREATE INDEX IF NOT EXISTS idx_executed_trades_executed_at
    ON public.executed_trades (executed_at DESC);

CREATE INDEX IF NOT EXISTS idx_executed_trades_proposal_id
    ON public.executed_trades (proposal_id);

-- ============================================================================
-- 4. Automatic updated_at trigger for watchlist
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

-- ============================================================================
-- 5. Row Level Security (RLS)
--    - Backend uses SUPABASE_SERVICE_KEY (bypasses RLS).
--    - Dashboard uses SUPABASE_ANON_KEY: read-only on proposals/trades,
--      and scoped CRUD on watchlist (tighten to authenticated users if adding Auth).
-- ============================================================================
ALTER TABLE public.watchlist ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.trade_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.executed_trades ENABLE ROW LEVEL SECURITY;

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

GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.watchlist TO anon, authenticated, service_role;
GRANT SELECT ON public.trade_proposals TO anon, authenticated;
GRANT ALL ON public.trade_proposals TO service_role;
GRANT SELECT ON public.executed_trades TO anon, authenticated;
GRANT ALL ON public.executed_trades TO service_role;

-- ============================================================================
-- 6. Supabase Realtime Publication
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
END $$;
