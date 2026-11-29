# TRADING AGENT RULEBOOK (NSE INDIA — ₹2,000 CAPITAL)

> **Directive for AI Agents:** All numeric limits, time windows, and anti-loss rules in this document are HARDCODED in Python. LLMs (Technical & News Agents) are strictly forbidden from overriding risk caps, widening stop-losses, or bypassing circuit breakers.

---

## 1. Capital, Fee & Position Constraints (Groww)
- **Starting Capital:** ₹2,000
- **Max Open Positions:** `1` (until account equity ≥ ₹10,000)
- **Max Capital per Trade:** ₹1,900 (CNC Swing) | ₹3,800 (MIS Intraday, max 2x leverage)
- **Integer Quantities Only:** `qty = floor(allocated_capital / entry_price)`. Reject if `qty < 1`.
- **Eligible Universe:** Nifty 200 stocks only | Price: ₹100 – ₹1,850 | 20-Day Avg Volume > 5,00,000 shares.
- **Banned Instruments:** F&O, Penny stocks (< ₹50), ASM/GSM surveillance stocks.
- **Fee Guard:** Expected Net Profit (after ₹39.70 CNC / ₹13.20 MIS round-trip cost) MUST be **≥ 2.0× Initial Risk** (≥ 2.5× for CNC Swing), and total fees must be **< 20% of target profit**.

---

## 2. Operational Safety (Pre-Market & State Machine)
1. **Step 0 (NSE Holiday Check):** Check official NSE holiday calendar. On weekends/holidays, log one line and exit.
2. **Step 1 (Broker-Wins Reconciliation):** Compare Supabase ledger with Groww live holdings/orders. If they disagree, **Groww always wins**.
3. **Step 2 (Deposit/Withdrawal Detector):** Compare today's equity against yesterday's close + fills. Adjust `peak_value` for manual deposits/withdrawals. If unexplained variance > `2%`, set system state to `PAUSED` and alert Telegram.
4. **Step 3 (No Duplicates / Corporate Actions):** Never place a second order on a stock with an open/pending order. If a split, bonus, or merger is detected, freeze that stock and alert Telegram.

---

## 3. Gate 1: Intraday vs. Swing Classifier
Every watchlist candidate is classified into `SWING`, `INTRADAY`, or `IGNORE` before strategy evaluation:
- **Priority Rule:** If both trigger on the same day, `SWING` takes priority when Nifty 50 > 20/50 EMA; `INTRADAY` takes priority in choppy/bearish markets.
- **Route to `SWING` (CNC):**
  - Window: `09:30–10:15 IST` (Breakouts/EP) or `15:00–15:20 IST` (Daily Close).
  - Macro: Nifty 50 > 20 EMA & 50 EMA; Stock > 50 DMA & 200 DMA.
  - Volatility: 20-day ADR > `3.0%` (needed to clear +8% target over ₹39.70 CNC fee).
  - Earnings: No quarterly results within next 3 trading days.
- **Route to `INTRADAY` (MIS):**
  - Window: `09:30–12:00 IST` and `14:00–14:30 IST` ONLY (**exception:** `09:25–10:15 IST` allowed specifically for qualifying **Gap-and-Go** 2%–5% news-gap setups).
  - Volatility: 20-day ADR between `1.5%` and `4.0%`.
  - Volume: Intraday RVOL > `2.0x`.
- **Route to `IGNORE`:**
  - Dead zones (`09:15–09:25 IST` always, `09:25–09:30 IST` for non-Gap-and-Go, `12:00–13:30 IST`, after `14:30 IST` for MIS).
  - ADR < `1.0%` or > `8.0%`.

---

## 4. Gate 2: Strategy Arsenal

### A. Swing Strategies (CNC — Target: +8% to +15%+, Min R:R 1:2.5)
1. **Qullamaggie Momentum Breakout:** Prior 30%+ move in 1–3 months → 2–8 week tight consolidation surfing 10/20 DMA → breakout above 5m/15m ORH on high volume. Stop: Low of Day (max 1× ADR).
2. **Episodic Pivot (EP):** Stock flat 3–6 months → gaps up 5%–10%+ on major earnings/contract news with massive opening volume → enter on 5m/15m ORH break. Stop: Low of Day (max 1.5× ATR).
3. **Connors Mean-Reversion (RSI-2):** Stock > 200 DMA → 2–3 day sharp pullback (`RSI(2) < 10`) with no negative news → buy reversal. Exit on close > 5 DMA (or +6% to +8%). Hard stop: -3%.
4. **Minervini SEPA Pullback:** Price > 50 > 150 > 200 SMA, within 25% of 52W high → low-volume pullback to 20 EMA → green reversal candle with Volume > 1.5× 20D avg. Stop: -3% max.

### B. Intraday Strategies (MIS — Target: +1.5% to +2.5%, Min R:R 1:2.0)
1. **Opening Range Breakout (ORB) [09:30–10:30]:** 5m close outside 09:15–09:30 ORH/ORL + Volume > 2× avg + aligned with VWAP.
2. **Institutional VWAP Pullback [10:30–12:00]:** Clean trend above/below VWAP → light-volume pullback to VWAP → enter on rejection candle. Stop just beyond VWAP.
3. **Gap-and-Go [09:25–10:15]:** 2%–5% news gap → holds for 5–15m without fading → enter on new intraday high/low.
4. **Exhaustion Reversal to VWAP [10:30–14:00]:** Vertical spike far from VWAP, `RSI(14) > 80` (or `< 20`), long rejection wick, declining volume → target snapback to VWAP.

*Banned Strategies:* Scalping (< 1% target), Parabolic Shorting.

---

## 5. Gate 3: Hardcoded Anti-Loss Engine
1. **1× ADR Stop Filter:** If `abs(entry - stop_loss) > 1.0 * ADR` (or `1.5 * ATR` for EP), skip the trade. Never widen stops.
2. **Market Regime Kill-Switch:** Disable Swing Longs if Nifty 50 < 20 EMA.
3. **Dead-Zone & Auto Square-Off Guard:** No MIS entries during dead zones. Force-exit all MIS positions at **15:05 IST** (avoids Groww's ₹50 + GST penalty).
4. **Time Stop:** Exit flat Intraday trades after 90 minutes; exit Swing trades with < +3% gain after 10 trading days.
5. **Daily & Drawdown Circuit Breakers:** Max `2` Intraday or `1` Swing entry/day. Lock trading for the day on `2` consecutive losses OR `-₹100` daily loss. Set state to `PAUSED` at `-15%` drawdown from peak equity.
6. **No Averaging Down:** Strictly forbid adding to losing positions or moving stops further away.
7. **Breakeven Lock:** Move stop-loss to `entry + round_trip_fees` once trade reaches `+1.5R` (Intraday) or `+5%` (Swing).

---

## 6. Gate 4: Human-in-the-Loop Approval
- Proposals expire in **60 seconds**.
- On 1-click Approve (Telegram / Vercel PWA), re-check live Upstox LTP. Abort if slippage > `0.3%`.
- Place Limit Order + GTT/OCO Stop-Loss & Target via Groww API.
