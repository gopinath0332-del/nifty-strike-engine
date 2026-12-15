# Strategy #7 — Sensex CE (`strategy_7` / `SENSEX_CE_V1`)

**Status: ENABLED (`enabled: true`) with live Sensex support built. Order placement is still gated by `LIVE_ORDER_PLACEMENT` in `.env`, which I did not touch: with it false, Strategy #7 runs in simulation like the others.**
It ships with `enabled: false` until you approve enabling it (AGENTS.md §1, step 3).

A CE-only, 5-minute breakout strategy on the **BSE SENSEX** index options (BFO). The rules are the V9 breakout (as in Strategies #4 and #5) with three differences: the underlying is Sensex, the strike is picked by a fixed premium of about ₹500, and a CPR "not wide" filter is added.

## Settings (target `config/settings.yml` → `portfolio.strategies[strategy_7]`)

| Item | Value | Source |
|---|---|---|
| Underlying / exchange | SENSEX index (BSE), options on **BFO** | you |
| Timeframe | 5 minutes | you |
| Option | CE (call) only, 1 trade per day | you; the 1 trade per day is my assumption (Q4) |
| Entry window | candles opening from **09:15** (first signal at the 09:20 close) | you |
| Entry cutoff | 14:45 | **assumed**, same as the other strategies (Q4) |
| Hard EOD exit | **15:20** | you |
| Strike selection | `PREMIUM`: the CE whose LTP is nearest **₹500** | you (screenshot: "Premium near 500", current week, 1 lot) |
| Supertrend | ATR 10, factor 1.5 | you |
| RSI | length 14, entry when RSI > 70 | you |
| CPR | daily; narrow 0.2, moderate 0.5, wide 0.35 (see Q1) | you |
| Bollinger Bands | length 20, multiplier 2.5 | you |
| Stop-loss / trailing | **-17%** fixed option stop, no trailing (you tested trailing 15/10 and chose stop-only) | you |

## Entry (all must hold on a closed candle)
1. Close above Supertrend(10, 1.5) (green buy signal)
2. RSI(14) > 70
3. Close above the daily pivot R1, computed from the previous **Sensex** day's H/L/C
4. ~~CPR is not wide~~ **dropped** (see the decision below; the code keeps an optional `cpr_wide_threshold` param, unset)
5. Close above the upper Bollinger Band(20, 2.5)

## Exit (first to trigger)
1. Close below Supertrend (red sell signal), so `ST Flip Exit`
2. Option premium falls 17% below entry, so `Stop Loss (-17%)`
3. Hard EOD exit at 15:20, so `EOD 15:20 Exit`

## Proposed implementation (smallest change, after approval)

**Strategy code.** Do not write a new strategy class. Reuse `MomentumBreakoutCEStrategy` (the Strategy #4/#5 class, already CE-only with a configurable start time, Supertrend, RSI, BB and R1 breakout) and add one optional param, `cpr_wide_threshold`. When it is set, `evaluate()` blocks entry if the CPR width% is at or above it. `traditional_pivots()` already computes `cpr_width_pct`, so only the `is_wide` check is new. Register `strategy_7` / `SENSEX_CE_V1` in `registry.py`, and add `tests/test_sensex_ce_strategy.py` plus a `portfolio.strategies` entry.

**The engine is NIFTY-only today, and this is the real work.** I checked: nothing in the repo supports a second underlying. Every item below touches live order execution, so AGENTS.md §3.4 requires your explicit go-ahead on each. Backtest support is offline and safe; the live items are the risky ones.

| Area | Hard-wired to NIFTY | Needed |
|---|---|---|
| `session_manager.py` | `NIFTY_TOKEN = 256265`, backfill, WebSocket subscription, `NSE:NIFTY 50` LTP, one `CandleBuilder` fed from one spot | A per-strategy `underlying` (SENSEX = BSE index token, to be confirmed from Kite), a second candle feed and spot, and the ticker subscribed to both |
| `strike_selector.py` | NFO instrument list, 50-point strike step, `PREMIUM` = 1% of spot | BFO instruments, a 100-point step, and a `target_premium: 500` param (absolute, not % of spot) |
| `order_manager.py` | `EXCHANGE_NFO`, `NFO:` LTP, position adoption matches `sym.startswith("NIFTY")` | Exchange taken from config, and the adoption match scoped by underlying, or Sensex and NIFTY positions would be mistaken for each other |
| Lot size | global `trade.lot_size: 65` | A per-strategy lot size, read from the live BFO instrument master, not hardcoded |
| Charges | NSE charge rates in `position_sizer.py` | BSE option charges, which differ (see Q6) |
| Backtest | `run_portfolio_backtest.py` loads one NIFTY CSV, BS fallback names `NIFTY…` symbols | A `--tf-data`-style per-underlying CSV, a Sensex lot size, Sensex strike step and expiry, and a premium-₹500 model |
| Discord / state | NIFTY labels | Text only; `data/active_position_strategy_7.json` already works per strategy |

Recommended order: **(1)** backtest support only (offline, no live risk), **(2)** your review of results, **(3)** live support, still `enabled: false`, **(4)** your approval to enable.

## Data

No Sensex data exists in `data/` (only NIFTY files). After approval I will extend `scripts/fetch_historical.py` to accept an instrument token and run it with the existing authenticated Kite session, writing `data/sensex_5minute_from2020.csv` (never touching the default `*_2026.*` files; backtests use `--tag`).

Caveat: Kite serves **index candles only**. There is no historical option price data, so the backtest estimates the ₹500 strike and its P&L with Black-Scholes, as the NIFTY backtests do. Treat the results as approximate. In particular, a ₹500 premium on Sensex is deep or shallow in the money depending on the day's volatility and days to expiry, so the real delta swings more than NIFTY's fixed 0.65.

## Open questions (all resolved: you accepted every recommended default)

1. **CPR "wide" threshold.** The screenshot lists narrow 0.2, moderate 0.5, wide 0.35. That is inconsistent as a ladder, because wide is smaller than moderate. I read "wide" as a CPR width of **0.35% or more** of the pivot (the value labelled Wide), so entry needs width < 0.35%. If the screenshot is Streak's own (where the three fields may be defaults), say so and I will use 0.5 instead. I'll run both and report the difference.
2. **₹500 premium.** I read this as "pick the CE whose LTP is nearest ₹500" at entry time, current-week expiry, the same as the screenshot. On the 09:20 candle this is a different moneyness than at 14:00, since time value decays. Is that intended?
3. **Expiry.** Current weekly Sensex expiry, resolved from the live BFO instrument list. On expiry day, do you want it to roll to next week as `roll_if_today` does for NIFTY, or trade the same-day expiry?
4. **Entry cutoff and trade count.** You gave "Entry 9:15, Exit 15:20" but no last-entry time. I assumed 14:45 and 1 trade per day. OK?
5. **Capital pool.** It shares the portfolio wallet with the other strategies at 1 lot, as the others do. Each entry locks about ₹500 × Sensex lot size (lot size to be read from Kite). Confirm this should draw from the same pool.
6. **Costs.** I will model BSE option charges (a different exchange turnover rate from NSE's) and the same 0.5%-per-side slippage. I will confirm the rates before using them, and the report will show the full charges breakdown as usual.

## Backtest plan (after approval)

- Data: Sensex 5-minute candles, 2020-01-01 to today (fetched, as above).
- Run: `venv/bin/python scripts/run_portfolio_backtest.py --strategy strategy_7 --tag s7_sensex ...`, 1 lot, net of charges and slippage, CPR threshold variants from Q1 side by side.
- Report: trades, win rate, net P&L, max drawdown, worst trade, charges breakdown, and a per-year split (in Indian number format).
- Then a shared-wallet run with strategies 1, 2, 4, 5, to show what #7 adds to the portfolio.
- Docs to update on build: `README.md`, `docs/improvements.md`, and AGENTS.md §1 (strategy table) and §2 (baseline).

## Phase 1 status (offline backtest) — done

Built: `strategy_7` in `config/settings.yml` (`enabled: false`), the `cpr_wide_threshold` entry filter in `MomentumBreakoutCEStrategy`, `cpr_width_pct` in the live indicator dict (`base_v9.py`), `--token` in `scripts/fetch_historical.py`, `scripts/run_sensex_backtest.py`, and `tests/test_sensex_ce_strategy.py`. Verified from Kite: SENSEX token 265, BFO lot size 20, Thursday weekly expiry, 100-point strikes, and BSE exchange charge 0.0325% (virtual contract note, no order placed).

Data: `data/sensex_5minute_from2020.csv` (129,006 candles, 2020-01-01 to 2026-12-15).

## Backtest (2020-01-01 to 2026-12-15, 1 lot = 20 units, net of BSE charges and 0.5% slippage per side, IV 14%)

| Variant | Trades | Win rate | Net P&L | Max DD | Worst trade |
|---|---|---|---|---|---|
| **CPR width < 0.35% (spec)** | 389 | 44.7% | +₹1,72,654 | 31.67% | -₹5,672 |
| CPR width < 0.5% | 426 | 44.6% | +₹2,01,326 | 36.64% | -₹5,672 |
| No CPR filter | 447 | 44.7% | +₹2,32,355 | 24.93% | -₹9,694 |

Spec variant by year: 2020 -₹2,795 · 2021 +₹5,610 · 2022 +₹50,682 · 2023 +₹24,171 · 2024 +₹36,606 · 2025 +₹48,495 · 2026 +₹9,885. Costs are 28.2% of gross (charges ₹27,624, slippage ₹40,026).

Reading the results:
- The CPR "not wide" filter **reduces** net P&L here (-₹59,701 vs no filter), though it cuts the worst trade. It does not clearly earn its place; your call whether to keep it as specified.
- Profit is concentrated: 28 EOD-held trades make +₹1,23,489 of the +₹1,72,654, and the 361 ST-flip exits make +₹49,165. The same pattern got Strategy #6 disabled, so review this before enabling.
- Max drawdown of 31.67% is on a ₹1,00,000 starting capital, with a 1-lot Sensex position costing about ₹10,000 of premium. It is not comparable to the NIFTY figures.
- Option prices are Black-Scholes estimates at a constant 14% IV, not real option data. Treat all numbers as approximate.
- Not yet run: the single shared-wallet backtest together with strategies 1, 2, 4 and 5. The portfolio script is NIFTY-only (one lot size, one strike model), so it needs a per-strategy underlying first.

## Update: stop-loss added, CPR filter dropped, trailing dropped

Same setup as the table above: 2020 to 2026-12-15, 1 lot, net of BSE charges and 0.5% slippage per side, IV 14%. The backtest re-prices the held strike at each candle's open, high and low (open first, then high, then low; a gap through the stop fills at the open).

| Stops | CPR filter | Trades | Win rate | Net P&L | Max DD | Worst trade |
|---|---|---|---|---|---|---|
| None | off | 447 | 44.7% | +₹2,32,355 | 24.93% | -₹9,694 |
| None | < 0.35% | 389 | 44.7% | +₹1,72,654 | 31.67% | -₹5,672 |
| **SL 17% only (current config)** | off | 447 | 41.2% | +₹1,97,248 | 23.64% | -₹2,038 |
| SL 17% only | < 0.35% | 389 | 42.2% | +₹1,59,797 | 25.24% | -₹2,038 |
| SL 17% + TSL 15/10 (tested, dropped) | off | 447 | 42.5% | +₹1,48,245 | 25.53% | -₹2,038 |
| SL 17% + TSL 15/10 | < 0.35% | 389 | 43.4% | +₹1,21,401 | 24.34% | -₹2,038 |

**Decisions (yours):** the CPR filter is dropped (with any stop it cost ₹27,000 to ₹37,000 of net P&L; the code keeps an optional unset `cpr_wide_threshold`), and the stop is 17% fixed with no trailing (the 15/10 steps cost about ₹49,000). Final run by year: 2020 -₹6,219, 2021 +₹36,093, 2022 +₹70,527, 2023 +₹24,033, 2024 +₹25,080, 2025 +₹45,987, 2026 +₹1,748. Exits: Supertrend flip 294 trades +₹2,62,748; 15:20 exit 32 trades +₹1,57,547; 17% stop 121 trades -₹2,23,047.

## Portfolio backtest (single shared wallet, 1 lot each)

Strategy #7 trades SENSEX, so the portfolio backtest replays it on Sensex candles (BS-priced, per-trade lot size, BSE charges) and keeps it off the NIFTY candles. This happens automatically when `strategy_7` is enabled and `--shared-wallet` is set. Without `--shared-wallet` the fixed and compounding paths assume one lot size, so Sensex strategies are skipped with a printed note. `--sensex-data PATH` overrides `data/sensex_5minute_from2020.csv`.

```bash
venv/bin/python scripts/run_portfolio_backtest.py --data-file data/nifty_5minute_from2020.csv \
    --tf-data 3:data/nifty_3minute_from2020.csv --start-date 2020-01-01 --end-date 2026-12-11 \
    --shared-wallet --tag pf_with_s7_sw_from2020
```

2020-01-01 to 2026-12-11, starting capital ₹1,00,000, net of charges and 0.5% slippage per side. The NIFTY portfolio is strategies 1, 2, 3, 4 and 5 (strategy_3 is `enabled: true` in `config/settings.yml` today). Re-run after the live work with the command above: the "With #7" column reproduced exactly (+₹6,51,989.73), and the fixed-lot run without `--shared-wallet` still gives the NIFTY-only +₹4,54,741.71.

| | Without #7 | With #7 |
|---|---|---|
| Trades | 1,517 | 1,964 |
| Net P&L | +₹4,54,742 | +₹6,51,990 |
| Max drawdown | 29.59% (Feb 2021) | 33.42% (Mar 2021) |
| Max concurrent positions | 4 | 5 |
| Skipped for cash | 0 | 0 |

Strategy #7 adds +₹1,97,248 (+43% on the base portfolio) for about 3.8 points more drawdown, with no trade skipped for cash. Per-year change: 2020 -₹6,219, 2021 +₹36,093, 2022 +₹70,527, 2023 +₹24,033, 2024 +₹25,080, 2025 +₹45,987, 2026 +₹1,748. The worst drawdown is in early 2021. Sensex option prices remain Black-Scholes estimates (14% IV).

## Phase 2: live Sensex support (built)

`strategy_7` is `enabled: true`. `src/underlyings.py` defines NIFTY and SENSEX (token, quote key, option exchange, strike step, exchange charge rate); a strategy picks its index with `params.underlying`.

| Area | What changed |
|---|---|
| Feed | `SessionManager` subscribes the Sensex index (token 265) next to NIFTY and keeps a separate spot, 5m candle builder and buffer, and daily pivots per extra underlying. Warm-up (daily bar + 250 five-minute candles) and the EOD watchdog's spot fallback also run per underlying. With no non-NIFTY strategy enabled, none of this exists and NIFTY runs exactly as before. |
| Strike selection | A second `StrikeSelector` for BFO (`name == SENSEX`). `PREMIUM` mode with `params.target_premium: 500` picks the CE whose live LTP is nearest ₹500, scanning ±5% of spot. `roll_if_expiry_day: false` trades the same-day contract on expiry day. A Sensex selector **never falls back to a NIFTY symbol**: no live quotes, or a best match more than 25% off ₹500, skips the entry and sends a Discord error. |
| Orders | `OrderManager` uses the underlying's exchange (BFO) for buy, sell and LTP lookups, and reads the lot size from the live BFO instrument master at every entry (`params.lot_size: 20` is only the initial value). Exit charges are requested for BFO; the offline estimate uses the BSE rate. Position-adoption checks match the underlying's own symbols. |
| Crash recovery | `StateManager` finds a recorded Sensex position by its exact symbol. Without this, a restarted engine would see "no NIFTY position", delete the state file and leave a live Sensex position unmanaged. Orphan scans stay NIFTY-only, so Sensex positions are never adopted by another strategy. |
| Tick stop-loss | The -17% stop is checked on every live option tick, as in Strategy #5. Sensex option tokens are resolved from the BFO list. |
| Alerts | Entry alerts say "SENSEX Spot" for Sensex trades. |

Tests (all mocked, no broker, Discord or Firestore calls): `tests/test_sensex_live.py`.

Not covered by tests, so check on the first live days (with `LIVE_ORDER_PLACEMENT=false` first):
- the Kite ticker subscription for token 265 and its index ticks;
- BFO `market_protection=-1` market orders, which I could not exercise without placing an order;
- the Discord morning briefing and EOD summary still show NIFTY only.
