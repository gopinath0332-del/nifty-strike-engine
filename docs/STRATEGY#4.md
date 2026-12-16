# Strategy #4 — Momentum Breakout CE (`strategy_4` / `MOMENTUM_BREAKOUT_CE_V1`)

Code: [`src/strategies/momentum_breakout_ce.py`](../src/strategies/momentum_breakout_ce.py). Same rules as Strategy #1 (V9), **CE leg only**, on 3-minute candles with its own indicator settings and trading window. Status: `enabled: true`.

## Settings (`config/settings.yml` → `portfolio.strategies[strategy_4]`)

| Item | Value |
|---|---|
| Timeframe | 3 minutes |
| Option | CE (call) only, 1 trade per day, strike by Delta 0.65 |
| Entry window | candles opening from **09:30** (first: 09:30–09:33) (`params.entry_start_time`) until 14:45 (`entry_cutoff_time`) |
| Hard EOD exit | **15:10** (`eod_exit_time`) |
| Supertrend | ATR 10, factor 2.3 |
| RSI | length 14, CE entry when RSI > 70 |
| Pivot points | daily, traditional (previous day H/L/C) |
| Bollinger Bands | length 15, multiplier 3 |

## Entry (all on a closed candle)
1. Close above Supertrend (bullish trend)
2. RSI(14) > 70
3. Close above daily traditional pivot R1
4. Close above the upper Bollinger Band

## Exit (first to trigger)
1. Supertrend flips bearish (candle closes below Supertrend) → `ST Flip Exit`
2. Hard EOD exit at 15:10 → `EOD 15:10 Exit`
