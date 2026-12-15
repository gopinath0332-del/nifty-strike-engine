# Strategy #8 — Sensex Narrow-CPR CE (`strategy_8` / `SENSEX_NARROW_CPR_CE_V1`)

**Status: BUILT and ENABLED (`enabled: true`, at your request), delta 0.55 strike, 15% fixed option stop, no trailing.** Order placement is still gated by `LIVE_ORDER_PLACEMENT` in `.env`, which I did not touch. With it false, Strategy #8 runs in simulation like the others. Decisions (yours, 2026-12-15): the name `SENSEX_NARROW_CPR_CE_V1`; backtest all three stop rules and choose; 14:45 cutoff, 1 trade a day, no expiry-day roll; enable; keep the 15% fixed stop with delta 0.55 (confirmed after the backtest). Results are in [Backtest results](#backtest-results-2020-01-01-to-2026-12-15) below. **Read the overlap section before going live.**

A CE-only, 5-minute breakout on **BSE SENSEX** index options (BFO). It uses Strategy #7's rules (Supertrend, RSI, pivot R1, upper Bollinger Band) with an RSI band of 68 to 80 instead of RSI > 70, and adds two filters: Williams %R above -10 and a narrow daily CPR.

### Name

You called it "Sensex-overbought". I suggest **`SENSEX_NARROW_CPR_CE_V1`**, labelled "Strategy #8 — Sensex Narrow-CPR CE", for two reasons:
- "Overbought" is already Strategy #6's name (`OVERBOUGHT_ZONE_CE_V1`).
- The RSI < 80 cap stops this strategy from buying the most overbought candles. What sets it apart from #7 is the narrow-CPR day filter.

Your name works as well. Tell me which one you want.

## Settings (target `config/settings.yml` → `portfolio.strategies[strategy_8]`)

| Item | Value | Source |
|---|---|---|
| Underlying / exchange | SENSEX index (BSE token 265), options on **BFO**, current-week contract | you |
| Timeframe | 5 minutes | you |
| Option | CE (call) only, 1 trade per day | you; the 1 trade per day is **assumed** (Q3) |
| Entry window | candles opening from **09:15** (first signal at the 09:20 close) | you |
| Entry cutoff | 14:45 | **assumed**, same as #7 (Q3) |
| Hard EOD exit | **15:20** | you |
| Strike selection | **`DELTA` 0.55** (chosen by the sweep below; `strike_selection_mode: "PREMIUM"` with `params.target_premium: 500` restores the ₹500 rule) | you asked for ₹500 and a delta sweep |
| Supertrend | ATR 10, factor 1.5 | you |
| RSI | length 14, entry when **68 < RSI < 80** | you |
| CPR | daily (Traditional), narrow when width ≤ **0.2%** of the pivot | you |
| Bollinger Bands | length 20, multiplier 2.5 | you |
| Williams %R | length 14, entry when **> -10** | you |
| Stop-loss / trailing | **-15% fixed option stop, no trailing** (best of the three variants below) | screenshot, chosen by backtest |
| Lot / sizing | 1 lot (BFO lot size read live from Kite, currently 20), shared wallet | same as #7 |

## Entry (every condition must hold on a closed candle)
1. Close above Supertrend(10, 1.5) (green buy signal)
2. RSI(14) > 68
3. RSI(14) < 80
4. Williams %R(14) > -10
5. Close above the daily pivot R1, computed from the previous **Sensex** day's high, low and close
6. CPR is narrow: (TC − BC) / pivot × 100 ≤ 0.2, from the previous Sensex day
7. Close above the upper Bollinger Band(20, 2.5)

## Exit (first to trigger)
1. Close below Supertrend (red sell signal), giving `ST Flip Exit`
2. Hard EOD exit at 15:20, giving `EOD 15:20 Exit`
3. Option premium 15% below entry, giving `Stop Loss (-15%)` (checked on every live option tick)

## Open questions (resolved: see the status line)

1. **Stop-loss (blocks the build).** Your text lists only the Supertrend flip and the 15:20 exit. The last screenshot shows **SL 15%** and a **trailing stop X:15 / Y:10**, and you also wrote "rest of the terms are same as other strategy" (#7 uses a 17% fixed stop with no trailing). I recommend backtesting three variants side by side and letting you pick:
   - (a) no stop: Supertrend flip and EOD exit only (your text);
   - (b) 15% fixed option stop (screenshot, no trail);
   - (c) 15% stop with a 15/10 stepped trailing stop (the full screenshot; #7 dropped this setting because it cost about ₹49,000).
2. **CPR moderate and wide values.** The entry uses only "CPR is narrow", so the moderate (0.5) and wide (0.35) values play no part in the rules. I will leave them out of the config. Say so if you meant a different use for them.
3. **Cutoff and trade count.** Entry cutoff 14:45, 1 trade per day, and the same-day contract on expiry day (no roll), all as in #7. OK?
4. **Overlap with Strategy #7 (risk).** #8 is #7's signal plus three filters. The only entries #8 can take that #7 cannot are on candles with RSI between 68 and 70. So most #8 trades will open on the same day and in the same direction as a #7 trade, which **doubles the Sensex CE exposure** on those days (2 lots, two premiums locked from the shared wallet). The backtest will report how many #8 trades coincide with a #7 trade, and the portfolio drawdown with both strategies enabled, so you can judge whether #8 adds an edge or only adds size.

## Data

No fetch is needed. `data/sensex_5minute_from2020.csv` already covers **2020-01-01 to 2026-12-15** (129,006 five-minute candles, fetched for Strategy #7).

The narrow-CPR filter is not rare. On this data, 962 of 1,728 trading days (55.7%) have a previous-day CPR width ≤ 0.2% (median width 0.173%). Combined with the RSI band and the Williams %R filter, I expect roughly 100 to 200 trades over 7 years against #7's 447.

Caveat: Kite provides index candles only, so option prices are Black-Scholes estimates at a constant IV (14%, with 11% and 18% as robustness checks), as for #7. Treat the rankings as more reliable than the rupee figures.

## Proposed implementation (smallest change, after approval)

**No new strategy class.** Reuse `MomentumBreakoutCEStrategy` (already used by #4, #5 and #7). It is CE-only and already has the Sensex underlying, the start time, the option SL/TSL and the CPR-width filter. Three optional params, all off by default so #4, #5 and #7 are unchanged:

| Rule | How |
|---|---|
| CPR narrow (width ≤ 0.2) | new `params.cpr_narrow_threshold: 0.2`: entry is blocked when `cpr_width_pct` > 0.2 or unknown. This matches `traditional_pivots()`'s own `cpr_is_narrow` (≤ 0.2). The existing `cpr_wide_threshold` cannot be reused because it blocks at width ≥ the threshold, which is wrong at exactly 0.2. |
| RSI < 80 | new `params.rsi_max: 80`: entry is blocked when RSI ≥ 80 |
| Williams %R > -10 | new `params.williams_r_length: 14` and `params.williams_r_threshold: -10`: compute `williams_r` in `compute_indicators` only when the length is set, as #6 does, and block entry when it is ≤ -10 or unknown |
| RSI > 68 | the existing `params.rsi_overbought: 68` |

Files:
- `src/strategies/momentum_breakout_ce.py`: the three filters above.
- `src/strategies/registry.py` and `src/strategies/__init__.py`: register `strategy_8` / `SENSEX_NARROW_CPR_CE_V1`.
- `config/settings.yml`: a `strategy_8` entry with `enabled: false`, `underlying: SENSEX`, and the values in the settings table.
- `scripts/run_sensex_backtest.py`: it is hard-wired to `strategy_7` today. Add `--strategy` (default `strategy_7`), and compute and pass Williams %R into the indicator dict when the strategy sets `williams_r_length`. Without that, #8 would take zero trades. The in-sample and out-of-sample split uses the existing `--start-date`/`--end-date` flags.
- `tests/test_sensex_narrow_cpr_strategy.py`: each filter blocks or allows entry at its boundary (RSI 68/80, Williams %R -10, CPR 0.2), the NIFTY strategies are unaffected, and everything is mocked.
- The portfolio backtest needs no change. It already replays every enabled SENSEX strategy on Sensex candles under `--shared-wallet`.
- Live trading needs no change. #7 built the Sensex feed, BFO orders, delta and premium strike selection, and crash recovery per underlying, and #8 uses them through `params.underlying: SENSEX`. Only enabling it later touches live trading, and that needs your separate approval.
- Docs: this file, `README.md`, `docs/improvements.md`, and AGENTS.md §1 and §2.

## Backtest plan (after approval)

All runs: 2020-01-01 to 2026-12-15, 1 lot, net of BSE charges and 0.5% slippage per side, with the charges breakdown shown, in Indian number format.

1. **Stop variants (Q1)** at the ₹500 premium: (a) none, (b) SL 15%, (c) SL 15% + TSL 15/10. For each: trades, win rate, net P&L, max drawdown, worst trade, profit factor, by-year split, and exit-reason split. The exit-reason split matters because #6 and #7 both earned most of their profit from a few EOD-held trades.
2. **Delta sweep** 0.30 to 0.90 in 0.05 steps, plus ₹500 premium, using the stop rule you pick in step 1. I'll rank by **net P&L per point of max drawdown**, profitable years and profit factor, not by raw P&L. Raw P&L rises with delta only because a higher delta deploys more premium. The sample is small (about 100 to 200 trades), so:
   - choose the delta on **2020 to 2023** and confirm it on **2024 to 2026** (out of sample);
   - recommend the middle of the best plateau, not a single peak;
   - repeat at IV 11% and 18%.
3. **Overlap with #7:** the count of #8 trades on the same day as a #7 trade, and their combined P&L.
4. **Portfolio:** a single shared wallet with strategies 1 to 5 and #7, with and without #8 (`run_portfolio_backtest.py --shared-wallet --tag pf_with_s8_sw_from2020`), showing the change in net P&L and max drawdown.

Reports go to `data/portfolio_backtest_report_s8_*.html` and `data/s8_delta_sweep_summary.csv`. Custom tags only, so no default `*_2026.*` file is touched.

## What was built

- `src/strategies/momentum_breakout_ce.py`: optional `cpr_narrow_threshold`, `rsi_max`, `williams_r_length` / `williams_r_threshold` params (off unless set, so #4, #5 and #7 are unchanged).
- `src/strategies/registry.py`: `strategy_8` / `SENSEX_NARROW_CPR_CE_V1`.
- `config/settings.yml`: the `strategy_8` entry.
- `scripts/run_sensex_backtest.py`: `--strategy` (default `strategy_7`), Williams %R in the indicator dict, and `--tsl TRIGGER,MOVE`.
- `tests/test_sensex_narrow_cpr_strategy.py` (each filter at its boundary, the 15% stop, Williams %R only when configured, #7 unaffected). `tests/test_sensex_ce_strategy.py` and `tests/test_sensex_live.py` now expect two Sensex strategies.

Reproduce: `venv/bin/python scripts/run_sensex_backtest.py --strategy strategy_8 --tag s8_final_d055_sl15`.

## Backtest results (2020-01-01 to 2026-12-15)

1 lot (20 units), ₹1,00,000 starting capital, net of BSE charges and 0.5% slippage per side. Option prices are Black-Scholes at a constant IV (14% unless stated). 218 trades in every row, because the stop and the strike do not change the entry signal. Net P&L / max DD is net P&L in rupees per percentage point of max drawdown.

### 1. Stop rule (at the ₹500 premium you asked for)

| Stop | Win rate | Net P&L | Max DD | Profit factor | Worst trade | Net P&L / max DD |
|---|---|---|---|---|---|---|
| (a) None: ST flip and EOD only | 48.6% | +₹1,13,490 | 23.79% | 1.70 | -₹5,672 | 4,770 |
| **(b) SL 15% fixed** | 46.3% | **+₹1,33,017** | 17.39% | **1.98** | **-₹1,777** | **7,648** |
| (c) SL 15% + TSL 15/10 | 47.7% | +₹1,13,090 | 16.51% | 1.89 | -₹1,777 | 6,848 |

**(b) wins.** It has the most net P&L and the best profit factor, and it cuts the worst trade from -₹5,672 to -₹1,777.
- (c) gives back ₹19,927 of that for less than 1 point of drawdown. Across the delta sweep, trailing cut net P&L at every delta and every IV (for example, at delta 0.55 and 14% IV: +₹39,084 against +₹99,075).
- (a) earns 76% of its profit (+₹86,018) from 23 trades held to 15:20, the same fragile pattern that got #6 disabled. With the 15% stop, Supertrend-flip exits carry the result instead (+₹1,07,939 from 117 trades at delta 0.55).

### 2. Strike: delta sweep with the 15% stop

| Strike | Avg premium | Win rate | Net P&L | Max DD | Profit factor | Worst | Net P&L / max DD at 11% / 14% / 18% IV | 2020-23 / 2024-26 ratio (14% IV) |
|---|---|---|---|---|---|---|---|---|
| Delta 0.35 | ₹148 | 35.8% | +₹74,351 | 4.92% | 2.36 | -₹1,030 | 17,447 / 15,126 / 7,675 | 4,448 / 19,788 |
| Delta 0.45 | ₹212 | 38.1% | +₹88,391 | 6.19% | 2.24 | -₹1,528 | 20,098 / 14,276 / 10,109 | 4,494 / 17,967 |
| Delta 0.50 | ₹259 | 39.0% | +₹94,764 | 5.66% | 2.17 | -₹1,831 | 18,247 / 16,750 / 11,369 | 5,450 / 16,736 |
| **Delta 0.55** | ₹301 | 39.4% | **+₹99,075** | 6.45% | 2.10 | -₹1,997 | 18,166 / 15,349 / **12,868** | 5,173 / 15,420 |
| Delta 0.60 | ₹340 | 39.9% | +₹99,047 | 7.33% | 1.98 | -₹2,356 | 16,467 / 13,512 / 11,504 | 4,577 / 13,453 |
| Delta 0.65 | ₹402 | 42.2% | +₹1,21,446 | 7.44% | 2.12 | -₹2,753 | 15,838 / 16,315 / 10,901 | 6,801 / 12,597 |
| Delta 0.75 | ₹520 | 44.0% | +₹1,35,920 | 8.88% | 2.05 | -₹3,649 | 15,774 / 15,298 / 9,016 | 5,839 / 12,748 |
| Delta 0.90 | ₹835 | 45.0% | +₹1,31,117 | 13.92% | 1.75 | -₹5,779 | 13,540 / 9,418 / 6,336 | 3,804 / 7,538 |
| Premium ₹500 | ₹500 | 46.3% | +₹1,33,017 | 17.39% | 1.98 | -₹1,777 | 7,170 / 7,648 / 5,801 | 3,199 / 9,302 |

The full grid (every 0.05 step, all three stops, three IVs) is in `data/s8_delta_sweep_summary.csv`.

**Choice: delta 0.55.**
- Deltas 0.45 to 0.65 form a plateau. Picking the single best on 2020 to 2023 at 14% IV gives delta 0.65, but its lead does not hold at 11% or 18% IV.
- Delta 0.55 has the **best worst case across the three IV assumptions** (12,868 at 18% IV, ahead of 0.50's 11,369 and 0.65's 10,901).
- Out of sample (2024 to 2026) it keeps a high ratio (15,420).
- Every year is positive except 2020: -₹5,114, then +₹22,534, +₹8,613, +₹7,357, +₹25,796, +₹21,760, +₹18,130. Exits: Supertrend flip 117 trades +₹1,07,939; 15:20 exit 18 trades +₹55,772; 15% stop 83 trades -₹64,636.
- Costs: charges ₹13,507 and slippage ₹13,761, together 21.6% of gross.
- **Against the ₹500 premium:** ₹500 earns ₹33,942 more but with 17.39% drawdown against 6.45%. Your ₹500 rule is one config line away.

### 3. Overlap with Strategy #7 (important)

| | Trades | Net P&L |
|---|---|---|
| #8 trades on a day #7 also trades | 196 (90%) | +₹99,320 |
| #8 trades on days #7 does not trade | 22 | **-₹246** |

- 180 of the 218 trades are open at the same time as a #7 position, and 57 hold **the same contract**.
- So #8's profit comes from trading the same moves as #7 a second time. On their own, its trades break even. Enabling #8 is close to running #7 at 2 lots on narrow-CPR days, not adding a new edge.
- Live: the two strategies place separate orders (each with its own tag; the broker-position sync is off in multi-strategy mode), so a shared contract shows as 40 units at the broker. A restart while both hold it restores 20 units to each, and each exit sells only its own 20 (`test_strategies_7_and_8_sharing_one_sensex_contract_restore_and_sell_own_qty`, mocked). Still watch the first live days with `LIVE_ORDER_PLACEMENT=false`.

### 4. Portfolio (single shared wallet, 2020-01-01 to 2026-12-11, ₹1,00,000 start, 1 lot each)

| | Strategies 1 to 5 + #7 | + #8 |
|---|---|---|
| Trades | 1,964 | 2,182 |
| Net P&L | +₹6,11,382 | **+₹7,10,457** |
| Max drawdown | 22.76% | **25.44%** |
| Max concurrent positions | 5 | 6 |
| Skipped for cash | 0 | 0 |

#8 adds +₹99,075 (+16%) for 2.7 points more drawdown. Command: `run_portfolio_backtest.py --data-file data/nifty_5minute_from2020.csv --tf-data 3:data/nifty_3minute_from2020.csv --start-date 2020-01-01 --end-date 2026-12-11 --shared-wallet --tag pf_with_s8_sw_from2020`.

Reports: `data/portfolio_backtest_report_s8_final_d055_sl15.html` (final rule), `s8_prem500_nosl.html` (variant a at ₹500), and `pf_with_s8_sw_from2020.html` (portfolio).
