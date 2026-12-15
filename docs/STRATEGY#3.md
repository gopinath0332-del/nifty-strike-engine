# NIFTY Options Buying Strategy #3 (`ADVANCED_PE_V1`)

This document describes the complete trading rules, indicator parameters, strike selection, risk/exit controls, and portfolio integration plan for **Strategy #3 — Advanced PE-Only Strategy** in **Nifty Strike Engine**.

> **Status:** Approved (`timeframe_minutes: 5`, `eod_exit_time: "15:20"`, `warmup_candles: 500`, NIFTY 50 Spot 5m candles, `RSI(20) > 45` + Hard EOD exit, `enabled: false` initially).

---

## 1. Overview

| Parameter | Value | Source / Target |
| :--- | :--- | :--- |
| **Strategy ID** | `strategy_3` | `config/settings.yml` (`portfolio.strategies`) |
| **Strategy Name** | `ADVANCED_PE_V1` | `config/settings.yml` |
| **Instrument** | NIFTY 50 Index Options (`NFO` — **PE Buying only**, no CE) | `src/strike_selector.py` |
| **Timeframe** | **5-minute** closed NIFTY 50 Spot candles (`500`-candle warmup and buffer for EMA 200, so the live value matches the backtest's full-history EMA) | `config/settings.yml` |
| **Trade Frequency** | **Max 1 trade per day** (PE only, no re-entry / no re-execute) | Strategy #3 engine |
| **Strike Selection** | **Delta-based (`\|Delta\| ≈ 0.65`)** | `src/strike_selector.py` |
| **Expiry** | Current weekly expiry; rolls to next week on expiry day | `src/strike_selector.py` |
| **Position Sizing** | **Global `sizing` settings** (shared `PositionSizer` pool) | `config/settings.yml` (`sizing`) |
| **Entry Window** | `09:20 IST` (skipping opening candle `09:15–09:20`) to `< 14:45 IST` | `config/settings.yml` |
| **Hard EOD Exit** | `15:20 IST` | `config/settings.yml` |

---

## 2. Technical Indicators

Calculated on each closed 5-minute NIFTY 50 candle (`src/indicators.py`):

1. **Supertrend (`ATR = 10`, `Factor = 3.0`, `Buffer = 0.0`)**
   - Bearish trend confirmation (`close < st` / `bear_trend == True`).
2. **Exponential Moving Average (`EMA`, `Length = 200`)**
   - Long-term intraday trend filter (`close < ema_200`).
3. **Relative Strength Index (`RSI`, `Length = 20`)**
   - Bearish momentum entry filter (`rsi < 30`) and mean-reversion exit trigger (`rsi > 45`).
4. **Commodity Channel Index (`CCI`, `Length = 20`)**
   - Measures price deviation from its 20-period statistical mean using Typical Price $TP = \frac{H + L + C}{3}$:
     $$\text{CCI}_{20} = \frac{TP - \text{SMA}_{20}(TP)}{0.015 \times \text{MeanDeviation}_{20}(TP)}$$
   - Extreme bearish breakdown confirmation (`cci < -200`).
5. **Williams %R (`Length = 14`)**
   - Measures closing price position within the 14-period high-low range:
     $$\text{Williams \%R} = \frac{\text{Highest High}_{14} - \text{Close}}{\text{Highest High}_{14} - \text{Lowest Low}_{14}} \times (-100)$$
   - Deep bearish momentum confirmation (`williams_r < -85`).
6. **Central Pivot Range (`CPR`, Timeframe = `Day`, Category = `Traditional`)**
   - Computed from the previous trading day's High ($H$), Low ($L$), and Close ($C$):
     $$P = \frac{H + L + C}{3}, \quad BC = \frac{H + L}{2}, \quad TC = 2P - BC$$
     $$S_1 = 2P - H, \quad R_1 = 2P - L$$
   - **CPR Width %:**
     $$\text{CPR Width \%} = \frac{|TC - BC|}{P} \times 100$$
   - **Range Classification:**
     - **Narrow:** $\text{CPR Width \%} \le 0.2$ (`cpr_is_narrow == True`)
     - **Moderate:** $0.2 < \text{CPR Width \%} \le 0.5$
     - **Wide:** $\text{CPR Width \%} > 0.5$
   - Entry requires both `cpr_is_narrow == True` and `close < S1`.
7. **Bollinger Bands (`Length = 20`, `Multiplier = 2.0`)**
   - Volatility breakdown filter (`close < bb_lower`).

---

## 3. Entry Rules

Entries are evaluated **only on closed 5-minute candles** when all session guards pass:
- No position is currently open (`position is None`)
- `trade_today == 0` (maximum 1 trade per day)
- Opening candle (`09:15–09:20 IST`) is skipped (`skip_first_candle: true`)
- Candle timestamp is strictly before `14:45 IST` (`entry_cutoff_time: "14:45"`)

### Put (PE) Entry — Bearish Breakdown
All **eight** conditions must hold simultaneously (`AND`):
```text
close < st  (bear_trend == True, Supertrend 10, 3.0)
AND close < ema(length=200)
AND rsi(length=20) < 30
AND cci(length=20) < -200
AND williams_r(length=14) < -85
AND close < S1 (Traditional Daily Pivot S1)
AND cpr_is_narrow == True (CPR Width % <= 0.2)
AND close < bb_lower(length=20, mult=2.0)
```
*(No CE entries are taken by Strategy #3.)*

---

## 4. Strike Selection & Position Sizing

- **Strike Selection:** Uses `strike_selection_mode: "DELTA"` with `target_delta: 0.65` (closest available 50-point NIFTY PE strike on the current weekly expiry, rolling to next week on expiry day).
- **Position Sizing:** Reads position size from the **global `sizing` configuration** (`config/settings.yml` → `sizing.mode`, `trade.lot_size`, and shared `PositionSizer`).

---

## 5. Exit Rules

An open PE position is closed immediately when **either** of the following conditions triggers (whichever occurs first):

1. **RSI Mean-Reversion Exit:**
   - On a closed 5-minute candle, `rsi(length=20) > 45` → Exit (`"RSI > 45 Exit"`).
2. **Hard EOD Exit:**
   - Time `>= 15:20 IST` (`eod_exit_time: "15:20"`) → Force-close any open position.

*(No trailing stop-loss, re-entry, or re-execute is enabled, matching the reference screenshots.)*

---

## 6. Planned Portfolio Integration (Upon Approval)

1. **`src/indicators.py`:**
   - Add `ema(df, length=200)` (appends `ema_<length>` or `ema`).
   - Add `cci(df, length=20)` (appends `cci`).
   - Extend `traditional_pivots` (or add `cpr(df, narrow_threshold=0.2, ...)`) to compute `cpr_tc`, `cpr_bc`, `cpr_width_pct`, and `cpr_is_narrow`.
   - Extend `apply_all(...)` with optional `ema_length`, `cci_length`, and `cpr_narrow_threshold` parameters so Strategies #1 and #2 remain unaffected.
2. **`src/strategies/advanced_pe.py`:**
   - Implement `AdvancedPEStrategy(BaseStrategy)` with PE-only 8-condition entry and `RSI(20) > 45` exit.
3. **`src/strategies/registry.py` & `config/settings.yml`:**
   - Register `ADVANCED_PE_V1` / `strategy_3` and add `strategy_3` under `portfolio.strategies` (using global `sizing`).
4. **Backtest & Unit Tests:**
   - Add unit tests for `ema`, `cci`, `cpr` (`cpr_is_narrow`), and Strategy #3 entry/exit rules in `tests/`.
   - Verify portfolio backtesting via `scripts/run_portfolio_backtest.py` and full `pytest tests/ -v`.

---

## 7. Approved Decisions

1. **Data Source:** NIFTY 50 Spot 5-minute candles (same as Strategy #1).
2. **Session Timing:** `entry_cutoff_time: "14:45"`, `eod_exit_time: "15:20"`, `skip_first_candle: true`.
3. **Warmup Candles:** `300` candles for `EMA(200)` convergence.
4. **Exit Rules:** Strictly `RSI(20) > 45` or Hard EOD Exit (`15:20 IST`).
5. **Initial State:** `enabled: false` in `config/settings.yml` until all portfolio strategies are added.
