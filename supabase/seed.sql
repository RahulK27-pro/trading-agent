-- Starter NSE Blue-Chip Watchlist Seed
-- Run after supabase/schema.sql (already applied to project nsskoegcygfdfwebzlxc).

INSERT INTO public.watchlist (symbol, company_name, isin, exchange, is_active)
VALUES
    ('RELIANCE', 'Reliance Industries Limited', 'INE002A01018', 'NSE', true),
    ('TCS', 'Tata Consultancy Services Limited', 'INE467B01029', 'NSE', true),
    ('HDFCBANK', 'HDFC Bank Limited', 'INE040A01034', 'NSE', true),
    ('INFY', 'Infosys Limited', 'INE009A01021', 'NSE', true),
    ('ICICIBANK', 'ICICI Bank Limited', 'INE090A01021', 'NSE', true)
ON CONFLICT (isin) DO NOTHING;
