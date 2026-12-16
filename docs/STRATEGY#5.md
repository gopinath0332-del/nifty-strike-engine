# Strategy #5 — Gap Up Call (`strategy_5` / `GAP_UP_CALL_V1`)

Code: [`src/strategies/momentum_breakout_ce.py`](../src/strategies/momentum_breakout_ce.py), the same class as Strategy #4, with `params.require_green_candle: true` and a fixed option stop-loss (`params.initial_sl_pct`). The rules are Strategy #4's (V9 breakout, **CE leg only**) plus a green-candle filter, on 5-minute candles. Status: `enabled: true`.

"Gap up call" is only a name. The rules do not check for a gap.

## Settings (`config/settings.yml` → `portfolio.strategies[strategy_5]`)

| Item | Value |
|---|---|
| Timeframe | 5 minutes |
| Option | CE (call) only, 1 trade per day, strike by Delta 0.65 |
| Entry window | candles opening from **09:15** (first signal at the 09:20 close of the 09:15–09:20 candle) until 14:45 (`entry_cutoff_time`) |
| Hard EOD exit | **15:20** (`eod_exit_time`) |
| Supertrend | ATR 10, factor 1.8 |
| RSI | length 20, CE entry when RSI > 68 |
| Pivot points | daily, traditional (previous day H/L/C) |
| Bollinger Bands | length 20, multiplier 3.3 |
| Option stop-loss | 13% below entry premium (`initial_sl_pct: 0.13`) |
| Trailing stop | none (tested and dropped: see the backtest below) |

## Entry (all must hold on a closed candle)
1. Close above Supertrend (bullish trend, green buy signal)
2. RSI(20) > 68
3. Close above daily traditional pivot R1
4. Close above the upper Bollinger Band (20, 3.3)
5. Close above the same candle's open (green candle; `require_green_candle`)

## Exit (first to trigger)
1. Supertrend flips bearish (candle closes below Supertrend, red sell signal) → `ST Flip Exit`
2. Option premium falls 13% below entry → `Stop Loss (-13%)`
3. Hard EOD exit at 15:20 → `EOD 15:20 Exit`

The stop is checked on every live option tick (as in Strategy #2). In the backtest, each candle's low is converted into an option price using delta.

## Backtest (2020-01-01 to 2026-12-11, 1 lot, net of charges and 0.5% slippage per side)

| Variant | Trades | Win rate | Net P&L | Max DD | Worst trade |
|---|---|---|---|---|---|
| No stop | 153 | 45.1% | +₹21,253 | 16.57% | -₹6,434 |
| **SL 13% only (live)** | 153 | 41.2% | +₹23,725 | 10.84% | -₹2,214 |
| SL 13% + TSL 13/10 | 153 | 39.9% | +₹23,656 | 11.28% | -₹2,213 |

Strategy #5 runs on its own and does not skip days when Strategy #1 or #4 already holds a CE position.
