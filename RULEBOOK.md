# TRADING AGENT RULEBOOK (NSE INDIA — UNIFIED MULTI-TIER BLUEPRINT)

> **Directive for AI Agents:** All numeric limits, Groww fee formulas, market-regime rules, hygiene shields, time windows, and anti-loss rules in this document are HARDCODED in Python (`backend/app/config.py`, `backend/app/engine/regime.py`, `backend/app/engine/hygiene.py`). LLMs (Technical & News Agents) are strictly forbidden from overriding risk caps, widening stop-losses, or bypassing circuit breakers.

---

## 1. Multi-Tier Capital Architecture & Feature Locks (Groww)

| Tier | Equity Band | Max Open Positions | Risk / Trade | Daily Loss Cap | Max MIS Leverage | CNC Price Bounds | Strategy / Trim Feature Flags |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **PHASE_1** | `< ₹25,000` | `1` | `3.0%` (₹60 cap at ₹2,000) | `5.0%` (₹100 cap at ₹2,000) | `2.25x` (₹4,500 at ₹2,000) | ₹100 – ₹750 unconditional (`₹750 – ₹1,850` high-conviction / Gap-and-Go `<=` CNC cap) | **Locked:** `CONNORS_RSI2`, `BOLLINGER_ZSCORE`, `VWAP_2SD_FADE`, `CNC_PARTIAL_TRIMS`<br>**Unlocked:** `DARVAS_BOX`, `AVWAP_PULLBACK` |
| **PHASE_2** | `₹25,000 – < ₹1,00,000` | `3` | `1.5%` | `2.0%` | `2.0x` | `>= ₹100` (unrestricted upper) | **All Unlocked** |
| **PHASE_3** | `>= ₹1,00,000` | `6` | `1.0%` | `2.0%` | `1.0x` | `>= ₹100` (unrestricted upper) | **All Unlocked** |

- **Integer Quantities Only:** `qty = floor(allocated_capital / entry_price)`. Reject if `qty < 1`.
- **Phase-1 Capital-Floor Protection:** In `PHASE_1`, Groww's fixed fees make sub-`₹1,900` CNC and sub-`₹3,500` MIS orders mathematically unviable. Regime 2 (`0.75` throttle) therefore keeps viable `₹1,900` CNC / `₹4,500` MIS sizing and `₹60` risk cap instead of sub-fee truncation; Regime 3 (`0.50` throttle) keeps `₹4,500` MIS sizing (`1` viable trade) while throttling max rupee risk to `max(₹45, max_risk × throttle)` (Regime 4 remains `0%` cash preservation).
- **Exact Groww Round-Trip Fee Engine (`calculate_groww_round_trip_fee`):**
  - **Brokerage:** `min(₹20, max(₹5, 0.1% × leg_value))` per buy/sell leg (`1 buy + num_exits sells`).
  - **CNC DP Charge (DP Lock `< ₹25k`):** `₹23.60 × num_exits` (`₹20 + 18% GST` per sell transaction). `CNC_PARTIAL_TRIMS` is **locked** in `PHASE_1` (`< ₹25,000`) to prevent multiple ₹23.60 DP charges from eroding small positions. (`MIS` DP charge = `₹0`).
  - **Statutory Charges:** STT (`0.1%` both sides CNC / `0.025%` sell-side MIS), Stamp Duty (`0.015%` buy CNC / `0.003%` buy MIS), NSE Exchange Txn (`0.00307%` both sides), SEBI Turnover (`0.0001%` both sides), IPFT (`0.0001%` both sides), plus `18% GST` on `(brokerage + exchange + SEBI + IPFT)`.
  - **Reference Benchmarks (1 exit):** ~`₹39.63` at `₹1,900` CNC | ~`₹13.16–₹13.41` at `₹3,800–₹4,500` MIS.
- **Fee Guard:** Expected Net Profit (after exact Groww round-trip fees) MUST be **≥ 2.0× Initial Risk** (`≥ 2.5×` for CNC Swing), and total fees must be **< 20% of target profit**.

---

## 2. Operational Safety (Pre-Market & State Machine)
1. **Step 0 (NSE Holiday Check):** Check official NSE holiday calendar. On weekends/holidays, log one line and exit.
2. **Step 1 (Broker-Wins Reconciliation):** Compare Supabase ledger with Groww live holdings/orders. If they disagree, **Groww always wins**.
3. **Step 2 (Deposit/Withdrawal Detector):** Compare today's equity against yesterday's close + fills. Adjust `peak_value` for manual deposits/withdrawals. If unexplained variance > `2%`, set system state to `PAUSED` and alert Telegram.
4. **Step 3 (No Duplicates / Corporate Actions):** Never place a second order on a stock with an open/pending order. If a split, bonus, or merger is detected, freeze that stock for `5` days and alert Telegram.

---

## 3. Mandatory Exchange Hygiene Shield & Fundamental Swing Screen
Every candidate MUST pass `check_exchange_hygiene` before strategy evaluation:
- **Eligible Universe:** Nifty 200 / Nifty 500 liquid equities (`>= ₹100` price).
- **Banned / Hard-Rejected:** F&O, Penny stocks (`< ₹100`), **ASM / GSM / ESM** surveillance stocks, **Trade-to-Trade (T2T)** segment, frozen stocks, and narrow circuit bands (`<= ±5.0%`, i.e., ±2% / ±5% circuit stocks).
- **Liquidity Gate:** 20-day avg daily volume `>= 5,00,000` shares AND daily turnover `>= ₹10 Cr` (`>= ₹5 Cr` allowed on qualifying catalyst/EP days).
- **Promoter Pledge Gate:** Reject if promoter pledge `>= 10.0%` OR pledge is rising.
- **Event Blackout & Freeze:**
  - `SWING` (non-EP / non-catalyst): Reject if quarterly earnings are within `0–3` trading days.
  - All modes: Freeze for `0–5` days after any corporate action (split, bonus, merger).
- **Fundamental Swing Screen (`check_fundamental_screen`, enforced on populated metrics):**
  - **Non-Financials:** `EPS YoY >= 25%`, `Sales YoY >= 20%`, `ROE >= 17%`, `ROCE >= 20%`, `Debt/Equity < 0.5` (`< 1.0` for capex/industrials).
  - **Banks / NBFCs / Financials:** Drop Debt/Equity check; require `ROE >= 13%` and stable/improving NPA trend.

---

## 4. 4-Tier Market-Regime Engine (`regime.py`)
Evaluated using Nifty 50 (`20/50/200 EMA`), India VIX, and 5-day smoothed Nifty 200 breadth (`% > 50-DMA` and `% > 200-DMA`):

| Regime | Trigger Conditions | Allowed Modes | Size Throttle |
| :--- | :--- | :--- | :--- |
| **1 — `RISK_ON_BULL`** | Nifty > 20 EMA & 50 EMA, VIX `< 15`, 50-DMA breadth `>= 60%`, 200-DMA breadth `>= 50%` | `SWING`, `INTRADAY` | `1.00` (100%) |
| **2 — `NEUTRAL_ROTATIONAL`** | Choppy around 20–50 EMA, VIX `15–22`, or 50-DMA breadth `40%–60%` | `INTRADAY` (priority), `SWING` (selective) | `0.75` (75%) |
| **3 — `RISK_OFF_DISTRIBUTION`** | Nifty < 50 EMA, OR VIX `22–25`, OR 50-DMA breadth `20%–40%` (also fail-safe if Nifty close `<= 0`) | `INTRADAY` only | `0.50` (50%) |
| **4 — `DEEP_RISK_OFF_PANIC`** | Nifty < 200 EMA, OR VIX `> 25`, OR 50-DMA breadth `< 20%` | `CASH` only (no new longs) | `0.00` (0%) |

---

## 5. NSE 2026 Session Schedule (IST)
- **`09:12 IST`:** Pre-market routine, NSE holiday check, broker reconciliation, regime & breadth snapshot, watchlist hygiene scan.
- **`09:15 – 09:30 IST`:** Opening Volatility / Price Discovery Dead Zone (`09:15–09:25 IST` strictly blocked; `09:25–09:30 IST` allowed *only* for qualifying Gap-and-Go 2%–5% catalyst setups).
- **`09:30 – 12:00 IST`:** Primary Morning Execution Window (`SWING` breakouts/EP `09:30–10:15 IST`; `INTRADAY` ORB/VWAP/Gap-and-Go).
- **`12:00 – 13:30 IST`:** Midday Chop Dead Zone (strictly blocked for new entries).
- **`13:30 – 14:30 IST`:** Afternoon `INTRADAY` Window (no new `MIS` entries after `14:30 IST`).
- **`15:00 – 15:15 IST`:** Closing Institutional `SWING` Window (daily close confirmation entries).
- **`15:05 IST`:** Mandatory `MIS` Auto Square-Off Guard (force-exits all open `MIS` positions before Groww's square-off penalty).
- **`15:30 IST`:** NSE Market Close & End-of-Day Reconciliation / Ledger Snapshot.

---

## 6. Unified Strategy Arsenal

### A. Swing Strategies (CNC — Target: +8% to +15%+, Min R:R 1:2.5)
1. **Qullamaggie Momentum Breakout:** Prior 30%+ move in 1–3 months → 2–8 week tight consolidation surfing 10/20 DMA → breakout above 5m/15m ORH on high volume. Stop: Low of Day (max 1× ADR).
2. **Episodic Pivot (EP):** Stock flat 3–6 months → gaps up 5%–10%+ on major earnings/contract news with massive opening volume → enter on 5m/15m ORH break. Stop: Low of Day (max 1.5× ATR).
3. **Minervini SEPA Pullback:** Price > 50 > 150 > 200 SMA, within 25% of 52W high → low-volume pullback to 20 EMA → green reversal candle with Volume > 1.5× 20D avg. Stop: -3% max.
4. **Darvas Box Breakout (`DARVAS_BOX`):** Multi-week box high/low consolidation → high-volume breakout above box ceiling.
5. **Anchored VWAP Pullback (`AVWAP_PULLBACK`):** Pullback to key catalyst/breakout Anchored VWAP with buyer absorption.
6. **Connors Mean-Reversion (`CONNORS_RSI2` — Phase 2/3 only):** Stock > 200 DMA → 2–3 day sharp pullback (`RSI(2) < 10`) → buy reversal. Exit on close > 5 DMA (or +6% to +8%). Hard stop: -3%.
7. **Bollinger Z-Score (`BOLLINGER_ZSCORE` — Phase 2/3 only):** Mean-reversion entry on extreme negative Z-score within primary uptrend.

### B. Intraday Strategies (MIS — Target: +1.5% to +2.5%, Min R:R 1:2.0)
*Gate-1 Intraday RVOL Floor:* `>= 1.2x` (allows pullbacks, Virgin CPR, PDH/PDL sweeps, and declining-volume 2-SD fades to reach Gate 2, while `ORB` and `EP` still enforce `RVOL >= 2.0x` in Gate 2).
1. **Opening Range Breakout (ORB) [09:30–10:30]:** 5m close outside 09:15–09:30 ORH/ORL + Volume > 2× avg + aligned with VWAP.
2. **Institutional VWAP Pullback [10:30–12:00]:** Clean trend above/below VWAP → light-volume pullback to VWAP → enter on rejection candle. Stop just beyond VWAP.
3. **Gap-and-Go [09:25–10:15]:** 2%–5% news gap → holds for 5–15m without fading → enter on new intraday high/low.
4. **Exhaustion Reversal to VWAP [10:30–14:00]:** Vertical spike far from VWAP, `RSI(14) > 80` (or `< 20`), long rejection wick, declining volume → target snapback to VWAP.
5. **VWAP 2-SD Fade (`VWAP_2SD_FADE` — Phase 2/3 only):** Mean-reversion fade from +/-2 standard-deviation VWAP bands in rotational regimes.

*Banned Strategies:* Scalping (< 1% target), Parabolic Shorting, Averaging Down.

---

## 7. Hardcoded Anti-Loss Engine & Human-in-the-Loop Approval
1. **1× ADR Stop Filter:** If `abs(entry - stop_loss) > 1.0 * ADR` (or `1.5 * ATR` for EP), skip the trade. Never widen stops.
2. **Dead-Zone & 15:05 IST Auto Square-Off Guard:** No `MIS` entries during `09:15–09:25` (`09:25–09:30` non-Gap-and-Go), `12:00–13:30`, or after `14:30 IST`. Force-exit all `MIS` positions at **15:05 IST**.
3. **Time Stop:** Exit flat Intraday trades after 90 minutes; exit Swing trades with < +3% gain after 10 trading days.
4. **Daily & Drawdown Circuit Breakers:** Max `2` Intraday or `1` Swing entry/day in Phase 1. Lock trading for the day on `2` consecutive losses OR exceeding tier `daily_loss_pct`. Set state to `PAUSED` at `-15%` drawdown from peak equity.
5. **Breakeven Lock:** Move stop-loss to `entry + round_trip_fees` once trade reaches `+1.5R` (Intraday) or `+5%` (Swing).
6. **Human-in-the-Loop Approval:** Proposals expire in **60 seconds**. On 1-click Approve (Telegram / Vercel PWA), re-check live Upstox LTP, abort if slippage > `0.3%`, and place Limit Order + GTT/OCO Stop-Loss & Target via Groww API.
