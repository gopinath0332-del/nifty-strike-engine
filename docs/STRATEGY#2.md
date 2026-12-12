# NIFTY Options Buying Strategy #2 (`WILLIAMS_R_CE_V1`)

This document describes the complete trading rules, indicator parameters, strike selection, risk/exit controls, and portfolio integration plan for **Strategy #2 — Williams %R Strategy** in **Nifty Strike Engine**.

> **Status:** Approved (`eod_exit_time: "15:10"`, tick-by-tick option LTP SL/TSL, `enabled: true`).

---

## 1. Overview

| Parameter | Value | Source / Target |
| :--- | :--- | :--- |
| **Strategy ID** | `strategy_2` | `config/settings.yml` (`portfolio.strategies`) |
| **Strategy Name** | `WILLIAMS_R_CE_V1` | `config/settings.yml` |
| **Instrument** | NIFTY 50 Index Options (`NFO` — **CE Buying only**, no PE) | `src/strike_selector.py` |
| **Timeframe** | **3-minute** closed candles (250-candle warmup) | `config/settings.yml` |
| **Trade Frequency** | **Max 1 trade per day** (CE only) | Strategy #2 engine |
| **Strike Selection** | **Delta-based (`\|Delta\| ≈ 0.65`)** | `src/strike_selector.py` |
| **Expiry** | Current weekly expiry; rolls to next week on expiry day | `src/strike_selector.py` |
| **Position Sizing** | **Global `sizing` settings** (shared `PositionSizer` pool) | `config/settings.yml` (`sizing`) |
| **Entry Window** | `09:18 IST` (skips opening candle `09:15–09:18`) to `< 14:45 IST` | `config/settings.yml` |
| **Hard EOD Exit** | `15:10 IST` | `config/settings.yml` |

---

## 2. Technical Indicators

Calculated on each closed 3-minute NIFTY 50 spot candle (`src/indicators.py`):

1. **Supertrend (`ATR = 10`, `Factor = 3.0`, `Buffer = 0.0`)**
   - Defines directional trend: `bull_trend` (uptrend / green buy signal) or `bear_trend` (downtrend / red sell signal).
2. **RSI (`Length = 14`)**
   - Bullish momentum confirmation (`rsi > 70`). The level comes from `indicators.rsi.overbought` in `config/settings.yml`; override it with `params.rsi_overbought`.
3. **Traditional Daily Pivots (`R1`, `S1`)**
   - Computed from the previous trading day's High, Low, and Close to confirm structural breakout above daily resistance (`close > R1`).
4. **Bollinger Bands (`Length = 15`, `Multiplier = 3.0`)**
   - Strategy-specific volatility expansion filter (`close > upper_bb`).
   - *Note:* Strategy #1 uses `(20, 2.0)` while Strategy #2 uses `(15, 3.0)` via per-strategy `params` in `config/settings.yml`.
5. **Williams %R (`Length = 14`)**
   - Measures closing price position within the 14-period high-low range:
     $$\text{Williams \%R} = \frac{\text{Highest High}_{14} - \text{Close}}{\text{Highest High}_{14} - \text{Lowest Low}_{14}} \times (-100)$$
   - Momentum confirmation: `williams_r > -30` (i.e., in the `0` to `-30` bullish zone).

---

## 3. Entry Rules

Entries are evaluated **only on closed 3-minute candles** when all session guards pass:
- No position is currently open (`position is None`)
- `trade_today == 0` (maximum 1 trade per day)
- Opening candle (`09:15–09:18 IST`) is skipped (`skip_first_candle: true`)
- Candle timestamp is strictly before `14:45 IST` (`entry_cutoff_time: "14:45"`)

### Call (CE) Entry — Bullish Breakout
All five conditions must hold simultaneously:
```text
bull_trend == True
AND rsi > 70
AND close > R1
AND close > upper_bb(length=15, mult=3.0)
AND williams_r(length=14) > -30
```
*(No PE entries are taken by Strategy #2.)*

---

## 4. Strike Selection & Position Sizing

- **Strike Selection:** Uses `strike_selection_mode: "DELTA"` with `target_delta: 0.65` (closest available 50-point NIFTY CE strike on the current weekly expiry, rolling to next week on expiry day).
- **Position Sizing:** All portfolio strategies read position size from the **global `sizing` configuration** (`config/settings.yml` → `sizing.mode`, `trade.lot_size`, and shared `PositionSizer`), never from hardcoded or per-strategy lot overrides.

---

## 5. Exit Rules

An open CE position is closed immediately when **any** of the following four conditions triggers (whichever occurs first):

1. **Supertrend Flip (Spot Trailing Stop-Loss):**
   - On a closed 3-minute NIFTY spot candle, `bear_trend == True` → Exit (`"ST Flip Exit"`).
2. **Initial Stop-Loss (`-13%`):**
   - Option premium drops `13%` below entry price (`option_ltp <= entry_price * 0.87`) → Exit (`"Stop Loss (-13%)"`).
3. **Stepped Trailing Stop-Loss (`X = 15%`, `Y = 10%`):**
   - Every time the option premium moves `+15%` (`X%`) in the profit direction (relative to entry price), the active stop loss ratchets up by `+10%` (`Y%`) of entry price and never moves backward:
     - **At Entry ($P_0$):** Initial SL = $P_0 \times (1 - 0.13) = 0.87\,P_0$ (`-13%`)
     - **Step 1 ($+15\%$):** Option hits $1.15\,P_0$ → SL moves to $0.97\,P_0$ (`-3%`)
     - **Step 2 ($+30\%$):** Option hits $1.30\,P_0$ → SL moves to $1.07\,P_0$ (`+7%` locked in)
     - **Step 3 ($+45\%$):** Option hits $1.45\,P_0$ → SL moves to $1.17\,P_0$ (`+17%` locked in)
     - **General formula for step $k = \lfloor \frac{\text{LTP} - P_0}{0.15\,P_0} \rfloor$ ($k \ge 1$):**
       $$\text{SL}_k = P_0 \times (-0.13 + 0.10 \cdot k + 1)$$
   - `Book Profit` is disabled (no fixed profit cap).
   - If option LTP falls to or below the active $\text{SL}_k$ → Exit (`"Trailing SL Exit"`).
4. **Hard EOD Exit:**
   - Time `>= 15:10 IST` (`eod_exit_time: "15:10"`) → Force-close any open position.

*(Note: Initial `-13%` SL and `(15%, 10%)` stepped TSL are evaluated **tick-by-tick on live option LTP** in live/simulation mode.)*

---

## 6. Planned Portfolio Integration (Upon Approval)

1. **`src/indicators.py`:** Add `williams_r(df, length=14)` and support parameterized `bollinger_bands` / `apply_all` overrides for per-strategy indicator settings.
2. **`src/strategies/williams_r_ce.py`:** Implement `WilliamsRCEStrategy(BaseStrategy)` with CE-only entry, `(15, 3.0)` BB, `Williams %R(14) > -30`, `-13%` SL, and `(15%, 10%)` stepped TSL state tracking.
3. **`src/strategies/registry.py` & `config/settings.yml`:** Register `WILLIAMS_R_CE_V1` and add `strategy_2` under `portfolio.strategies` (using global `sizing`).
4. **`src/session_manager.py` & `src/state_manager.py`:** Ensure live option LTP ticks update/check the `-13%` SL & stepped TSL (and persist trailing SL state in `data/active_position_strategy_2.json` for crash recovery).
5. **Backtest & Unit Tests:** Add unit tests for `williams_r`, Strategy #2 entry/exit/TSL rules, and portfolio backtest support (`scripts/run_portfolio_backtest.py`).

---

## 7. Open Questions for Approval

Before starting implementation, please confirm these three details:

1. **Hard EOD Exit Time:** Section 1 states `15:20 IST` while Section 4 states `15:10 IST`. Which time should `strategy_2.eod_exit_time` use?
2. **SL / Trailing SL Evaluation Frequency (Live):** Should the `-13%` SL and `15% / 10%` stepped TSL be checked **tick-by-tick on live option LTP** (recommended, matches broker/AlgoTest behavior) or only on **3-minute candle closes**?
3. **Should `strategy_2` be `enabled: true` or `enabled: false`** initially in `config/settings.yml`?
