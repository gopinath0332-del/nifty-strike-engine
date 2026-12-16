# NIFTY Options Buying Strategy#1 (`NIFTY_OPTIONS_BUY_V9`)

This document describes the complete trading rules, strike selection logic, risk/exit controls, position sizing, and backtest rationale implemented in **Nifty Strike Engine**.

---

## 1. Overview

| Parameter | Value | Source |
| :--- | :--- | :--- |
| **Strategy Name** | `NIFTY_OPTIONS_BUY_V9` | `config/settings.yml` |
| **Instrument** | NIFTY 50 Index Options (`NFO` — CE / PE Buying only) | `src/strike_selector.py` |
| **Timeframe** | **5-minute** closed candles (250-candle warmup) | `config/settings.yml` |
| **Trade Frequency** | **Max 1 trade per day** (CE **or** PE, never both) | `src/signal_engine.py` |
| **Strike Selection** | **Delta-based (`\|Delta\| ≈ 0.65`)** *(configurable: `DELTA` or `PREMIUM`)* | `src/strike_selector.py` |
| **Expiry** | Current weekly expiry; rolls to next week on expiry day | `src/strike_selector.py` |
| **Position Sizing** | **Fixed 1 lot (`65` units)** *(optional `DYNAMIC` mode)* | `config/settings.yml` |
| **Entry Window** | `09:20 IST` (skips opening candle) to `< 14:45 IST` | `config/settings.yml` |
| **Hard EOD Exit** | `15:20 IST` (`timing.eod_exit_time`) | `src/signal_engine.py` |

---

## 2. Technical Indicators

Calculated on each closed 5-minute NIFTY 50 spot candle (`src/indicators.py`):

1. **Supertrend (`ATR = 10`, `Factor = 3.0`, `Buffer = 0.0`)**
   - Defines directional trend: `bull_trend` (uptrend) or `bear_trend` (downtrend).
2. **RSI (`Length = 14`)**
   - Momentum breakout confirmation (`> 70` for bullish momentum, `< 30` for bearish momentum).
3. **Bollinger Bands (`Length = 20`, `Multiplier = 2.0`)**
   - Volatility expansion filter (`close > upper_bb` or `close < lower_bb`).
4. **Traditional Daily Pivots (`R1`, `S1`)**
   - Computed from the previous trading day's High, Low, and Close to confirm structural breakout beyond daily resistance (`R1`) or support (`S1`).

---

## 3. Entry Rules

Entries are evaluated **only on closed 5-minute candles** when:
- No position is currently open (`position is None`)
- `trade_today == 0` (maximum 1 trade per day)
- Opening candle (`09:15–09:20 IST`) is evaluated normally (`skip_first_candle: false`)
- Candle timestamp is strictly before `14:45 IST` (`entry_cutoff_time: "14:45"`)

### Call (CE) Entry — Bullish Breakout
All four conditions must hold simultaneously:
```text
bull_trend == True
AND rsi > 70
AND close > R1
AND close > upper_bb
```

### Put (PE) Entry — Bearish Breakdown
All four conditions must hold simultaneously:
```text
bear_trend == True
AND rsi < 30
AND close < S1
AND close < lower_bb
```

The RSI levels (`70` / `30`) are set by `indicators.rsi.overbought` / `indicators.rsi.oversold` in `config/settings.yml`. Override them for this strategy with `params.rsi_overbought` / `params.rsi_oversold`.

---

## 4. Strike Selection (`|Delta| ≈ 0.65`)

Configured in `config/settings.yml` under `strike_selection`:

```yaml
strike_selection:
  mode: "DELTA"       # "DELTA" or "PREMIUM" (legacy 1% of spot)
  target_delta: 0.65  # Target |Delta|
```

### How Live Delta Selection Works (`src/strike_selector.py` + `src/greeks.py`)
1. **Target Expiry:** Picks the nearest active NIFTY weekly expiry from Kite NFO instruments. If today is expiry day, it automatically rolls to next week's expiry (`roll_if_today=True`).
2. **Candidate Scan:** Filters CE (or PE) strikes within `±1500` points of current NIFTY spot and fetches live LTPs in a single batch call.
3. **Implied Volatility & Delta:** For each strike with `LTP > 0`, solves Black-Scholes IV (Newton-Raphson with bisection fallback, `r = 6.5%`) and computes option Delta (`calculate_greeks`).
4. **Closest-Match Selection:** Picks the strike whose `|Delta|` is closest to `target_delta` (`0.65`). Since NIFTY strikes are spaced every `50` points, an exact `0.650` match is never required—the engine always picks the nearest available strike (e.g., `0.63` or `0.67`).
5. **No live quotes:** If Kite instruments or live LTP quotes are unavailable, the entry is skipped with a Discord error (`StrikeSelectionError`). The offline `select_strike_by_delta_fallback` (Black-Scholes, `IV = 14%`, `DTE = 4 days`) is used by backtests only: its symbol names are not real Kite tradingsymbols, so live orders for them would be rejected.

---

## 5. Exit Rules

An open position is closed immediately when either condition triggers (`src/signal_engine.py`):

1. **Supertrend Flip (Trailing Stop-Loss):**
   - **CE held** and `bear_trend == True` → Exit (`"ST Flip Exit"`)
   - **PE held** and `bull_trend == True` → Exit (`"ST Flip Exit"`)
2. **Hard EOD Exit:**
   - Time `>= eod_exit_time` (`15:20 IST`) → Force-close any open position (signal engine on candle close, plus an independent session watchdog that checks every 5s).

**Live exit safety (`src/order_manager.py`):**
- Before every exit SELL the engine re-reads `kite.positions()`. It sells at most the quantity the broker actually holds, so an exit can never open a naked short.
- If the broker shows no long position (for example you closed it manually in Kite), no order is sent. The trade is recorded as `"<reason> (closed at broker)"` at the price of your manual SELL from `kite.orders()`, and the engine state is cleared.
- If `kite.positions()` fails, the exit is skipped and retried on the next watchdog tick.
- If exit orders keep failing, Discord alerts on the 1st and 3rd failure only; after 3 failures the engine retries every 60s instead of every tick. Check the position manually when you see the second alert.

**Funds check before every order (BUY and SELL):**
- Before any order is sent to the exchange, the engine asks Kite `order_margins()` for that exact order. Kite nets existing positions, so closing a held long needs about ₹0 while a new or naked short needs full margin. If that call fails, entries fall back to premium × qty and exits to ₹0.
- The required amount is compared with `margins()` available cash. If funds are short, the order is **not sent**, Discord gets one `❌ <BUY|SELL> Order NOT Sent: Insufficient Funds` alert, and **no further orders are placed for the rest of that day** (no retries). Check the position in Kite and act manually.

---

## 6. Position Sizing

- **Current Mode (`FIXED`):** Trades `1` lot (`65` units) per signal.
- **Alternative Mode (`DYNAMIC`):** Supported in `src/position_sizer.py` (`alloc_pct: 0.35`, `max_lots: 10`). Note: if switching to `DYNAMIC` compounding in the future, `target_delta: 0.60` is recommended over `0.65` to keep per-lot premium lower and allow faster lot scaling.

---

## 7. Backtest Rationale (Why `0.65` Delta for Fixed Lot)

Backtested on **NIFTY 50 5-minute candles** (`2026-01-02` to `2026-11-06`, **133 trades**: 59 CE, 74 PE) using Black-Scholes pricing (`IV = 14%`, `r = 6.5%`, `1.0 pt` round-trip slippage, and NSE options buying charges) via `scripts/backtest_delta_selection.py`:

| Strike Selection | Avg Delta | Avg Prem (₹) | Win Rate | Profit Factor | Fixed 1-Lot Net P&L (₹) | Fixed Max DD (₹) | Return / DD |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1% Prem Target (Legacy)** | 0.713 | 239.6 | 48.9% | 1.72 | +1,39,561 | 18,925 | 7.37 |
| **Delta 0.50 (ATM)** | 0.502 | 135.7 | 47.4% | 1.96 | +1,24,894 | 14,545 | 8.59 |
| **Delta 0.55** | 0.550 | 157.2 | 48.1% | 1.97 | +1,37,667 | 16,081 | 8.56 |
| **Delta 0.60** | 0.600 | 181.9 | 48.1% | 1.90 | +1,41,007 | 17,198 | 8.20 |
| **Delta 0.65 (Selected)** | **0.652** | **210.1** | **48.1%** | **1.89** | **+1,50,531** | **18,411** | **8.18** |
| **Delta 0.70 (ITM)** | 0.700 | 241.4 | 48.1% | 1.86 | +1,56,037 | 19,664 | 7.94 |

- **Consistency over 1% Spot:** A fixed 1% premium target (`~₹240`) buys inconsistent deltas across the week (`0.55` to `0.90+`), resulting in the lowest Profit Factor (`1.72`) and negative CE P&L (`-₹3,228`) at 14% IV.
- **Why `0.65` for Fixed Lot:** Delivers `+₹10,970` higher net profit than the legacy 1% rule (`+₹1,50,531` vs `+₹1,39,561`) with lower max drawdown (`₹18,411` vs `₹18,925`), higher Profit Factor (`1.89` vs `1.72`), positive CE performance, and ~12% lower capital outlay per lot (`~₹13,657` vs `~₹15,574`).

---

## 8. Multi-Strategy Portfolio Architecture

The engine supports deploying multiple independent NIFTY options strategies (up to 7) as a single unified portfolio (`portfolio` section in `config/settings.yml`):

- **Strategy #1 (`strategy_1`):** Base CE/PE Breakout (`NIFTY_OPTIONS_BUY_V9`, 5m).
- **Enable / Disable Toggle:** Each strategy has `enabled: true/false` in `config/settings.yml` to control both live execution and portfolio backtesting.
- **Multi-Timeframe & Independent Concurrency:** `SessionManager` maintains a separate `CandleBuilder` and rolling buffer per unique `timeframe_minutes`. Each enabled strategy manages its own `SignalEngine`, `OrderManager`, and `data/active_position_<strategy_id>.json` state file, allowing simultaneous positions across strategies.
- **Shared Capital Pool:** All strategies draw from a single shared `PositionSizer` (`sizing.initial_capital`).
- **Discord & Firestore:** Discord embeds include the strategy label, ID, and timeframe; Firestore `record_entry()` persists `strategy_id`, `strategy_name`, and `strategy_details` on every opened trade.
- **Portfolio Backtest:** Run `python scripts/run_portfolio_backtest.py` to backtest all enabled strategies together against the shared capital pool.
