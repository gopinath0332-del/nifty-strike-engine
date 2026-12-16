# AGENTS.md — Nifty Strike Engine

Instructions for AI coding agents (Claude Code, Codex, Cursor, Copilot, etc.) working in this repository.
`CLAUDE.md` imports this file. Keep this file as the single source of agent guidance.

> **This engine can place real-money orders.** Read §3 (Safety) before changing anything in `src/`, `config/`, or `deploy/`.

---

## 1. Project Overview & Architecture

**Nifty Strike Engine** is an algorithmic options-**buying** engine for **NIFTY 50 Index Options (NFO)**. It is written in Python on **Zerodha Kite Connect** and runs headless in production on a **Raspberry Pi 5** (systemd: `deploy/nifty-strike-engine.service`). The repo is a Python port of a TradingView Pine Script strategy (`pine/`). The engine now runs a **multi-strategy portfolio** that shares one market feed and one capital pool.

### Core Runtime Flow
1. [`main.py`](main.py) loads settings ([`config/settings.py`](config/settings.py) ← `config/settings.yml` + `.env`), sets up logging, and starts [`SessionManager`](src/session_manager.py).
2. [`SessionManager`](src/session_manager.py) checks NSE trading days and hours ([`market_calendar.py`](src/market_calendar.py)), backfills warmup candles, streams ticks over the Kite WebSocket, and runs a background **session watchdog** (hard EOD exit, stale-feed recovery, 15:30 market close).
3. [`build_portfolio()`](src/strategies/registry.py) creates every `enabled` strategy from `portfolio.strategies`. Each strategy gets a `_StrategySlot` with its own timeframe [`CandleBuilder`](src/candle_builder.py), `OrderManager`, and state file.
4. On each closed candle, a strategy's `compute_indicators()` (built on [`indicators.py`](src/indicators.py)) and `evaluate()` produce a `SignalResult` ([`signal_engine.py`](src/signal_engine.py)).
5. [`StrikeSelector`](src/strike_selector.py) and [`greeks.py`](src/greeks.py) pick the contract: Black-Scholes `|Delta|` target, or PREMIUM mode (1% of spot). **Expiries come from the live Kite NFO instrument list.** `get_expiry()` / `get_expiry_date(as_of=...)` are offline estimates only (Tuesday weekly expiry from 1 Sep 2025, Thursday before, moved back a day for holidays). Use them only where no Kite session exists (fallback symbols, backtests), and pass `as_of` with the candle date in backtests.
6. [`OrderManager`](src/order_manager.py) and [`PositionSizer`](src/position_sizer.py) place or simulate orders, check margin, and size lots.
7. [`StateManager`](src/state_manager.py) persists open positions to `data/active_position_<strategy_id>.json` for crash recovery. [`DiscordNotifier`](src/discord_notifier.py) sends alerts and [`FirestoreService`](src/firestore_service.py) logs trades.

### Strategy Plugin Layer (`src/strategies/`)
| File | Role |
|---|---|
| [`base.py`](src/strategies/base.py) | `BaseStrategy` ABC: `compute_indicators`, `evaluate`, `on_entry_filled`, `on_exit_filled`, `restore_state`, optional `on_option_tick` (tick-level SL/TSL) |
| [`underlyings.py`](src/underlyings.py) | NIFTY (NFO) and SENSEX (BFO) definitions; a strategy's `params.underlying` picks its index, feed, option exchange and charge rate |
| [`registry.py`](src/strategies/registry.py) | `_STRATEGY_REGISTRY` maps both `id` and `name` to the class. `create_strategy`, `build_portfolio` |
| [`base_v9.py`](src/strategies/base_v9.py) | `strategy_1` / `NIFTY_OPTIONS_BUY_V9`: 5m Supertrend + RSI + BB + Pivot R1/S1 breakout, CE or PE |
| [`williams_r_ce.py`](src/strategies/williams_r_ce.py) | `strategy_2` / `WILLIAMS_R_CE_V1`: 3m CE-only, Williams %R, tick-level stepped trailing stop |
| [`advanced_pe.py`](src/strategies/advanced_pe.py) | `strategy_3` / `ADVANCED_PE_V1`: 5m PE-only, EMA200/CCI/CPR filters (currently `enabled: true` in `config/settings.yml`) |
| [`momentum_breakout_ce.py`](src/strategies/momentum_breakout_ce.py) | `strategy_4` / `MOMENTUM_BREAKOUT_CE_V1`: 3m CE-only V9 rules, Supertrend(10,2.3), BB(15,3), entries from 09:30, EOD 15:10 |
| (same file, `require_green_candle`) | `strategy_5` / `GAP_UP_CALL_V1`: 5m CE-only V9 rules + green candle (close > open), Supertrend(10,1.8), RSI(20) > 68, BB(20,3.3), option SL -13% (no trailing), EOD 15:20 |
| [`overbought_zone_ce.py`](src/strategies/overbought_zone_ce.py) | `strategy_6` / `OVERBOUGHT_ZONE_CE_V1`: 3m CE-only V9 rules + CCI(20) > 280 + Williams %R(14) > -15, Supertrend(10,2), RSI(14) > 78, BB(20,3), option SL -15% (no trailing), EOD 15:20 (currently `enabled: false`, see doc) |
| (same file) | `strategy_7` / `SENSEX_CE_V1`: 5m CE-only on **SENSEX** (BFO), Supertrend(10,1.5), RSI(14) > 70, R1, BB(20,2.5), delta 0.50 strike (the ₹500-premium rule is still supported), option SL -17% (no trailing), `enabled: true`. Trades via `params.underlying: SENSEX` (`src/underlyings.py`: BSE token 265, BFO orders, lot size read from the instrument master); backtest with `scripts/run_sensex_backtest.py`; see `docs/STRATEGY#7.md` |
| (same file) | `strategy_8` / `SENSEX_NARROW_CPR_CE_V1`: 5m CE-only on **SENSEX**, #7's rules with 68 < RSI(14) < 80 (`rsi_overbought` / `rsi_max`), Williams %R(14) > -10, narrow CPR (width ≤ 0.2%, `cpr_narrow_threshold`), delta 0.55 strike, option SL -15% (no trailing), EOD 15:20, `enabled: true`. 90% of its trades fall on #7 days; see `docs/STRATEGY#8.md` |

**To add a strategy:**
1. Subclass `BaseStrategy` in `src/strategies/<name>.py` and read tunables from `self.config.params`.
2. Register it under both its `id` and `name` in `registry.py`, and export it from `src/strategies/__init__.py`.
3. Add a `portfolio.strategies` entry in `config/settings.yml` (validated by `StrategyConfig`) with `enabled: false` until the user approves.
4. Add `tests/test_<name>_strategy.py`.
5. Document the rules in a new `docs/STRATEGY#N.md`.

---

## 2. Configuration & Production Baseline

- **`config/settings.yml` is the single source of truth** for strategy, indicator, timing, strike-selection, sizing, and portfolio parameters. `.env` holds **only** secrets and the live-trading gate (see `.env.example`).
- **Never hardcode** indicator periods, thresholds, lot sizes, or cutoff times in `src/` or `scripts/`. Read them from `get_settings()` or a strategy's `StrategyConfig` / `params`.
- Per-strategy values in `portfolio.strategies[*]` (`timeframe_minutes`, `eod_exit_time`, `skip_first_candle`, `params`, …) **override** the global `timing`/`indicators` values for that strategy.
- **Keep production values in `config/settings.yml`.** If you change parameters for a backtest experiment, restore the production baseline straight after (check with `git diff config/settings.yml`).

### Production Baseline (`config/settings.yml`)
| Category | Parameter | Production Value |
|---|---|---|
| **Strategy** | `strategy.name` | `NIFTY_OPTIONS_BUY_V9` |
| **Trade** | `trade.lot_size` / `max_trades_per_day` / `product` | `65` / `1` / `"NRML"` |
| **Strike** | `strike_selection.mode` / `target_delta` | `DELTA` / `0.65` |
| **Supertrend** | `atr_period` / `factor` / `buffer_points` | `10` / `3.0` / `0.0` |
| **RSI** | `length` / `overbought` (CE entry: RSI >) / `oversold` (PE entry: RSI <); per-strategy override via `params.rsi_overbought` / `params.rsi_oversold` | `14` / `70.0` / `30.0` |
| **Bollinger Bands** | `length` / `multiplier` | `20` / `2.0` |
| **Timing (IST)** | `candle_interval_minutes` / `entry_cutoff_time` / `eod_exit_time` | `5` / `"14:45"` / `"15:20"` |
| **Timing Guards** | `enforce_market_hours` / `skip_first_candle` / `warmup_candles` | `true` / `false` / `250` |
| **Sizing** | `sizing.mode` / per-strategy `portfolio.strategies[*].lots` (FIXED mode; replayed by `--shared-wallet`) | `FIXED` / `1` for every strategy |
| **Backtest** | `backtest.slippage_pct` | `0.5` (% of premium per side) |
| **Portfolio** | enabled strategies | `strategy_1` (5m, EOD 15:20), `strategy_2` (3m, EOD 15:10), `strategy_3` (5m PE-only), `strategy_4` (3m, entries from 09:30, EOD 15:10), `strategy_5` (5m, green candle, EOD 15:20), `strategy_7` (5m, **SENSEX** CE, EOD 15:20), `strategy_8` (5m, **SENSEX** narrow-CPR CE, EOD 15:20); `strategy_6` disabled |

---

## 3. Safety Guardrails (apply in every mode, including autonomous runs)

1. **Live trading:** NEVER set `LIVE_ORDER_PLACEMENT=true`. Without explicit user approval, NEVER modify or read `.env`, `config/serviceAccountKey.json`, or anything under `deploy/`.
2. **Git:** NEVER run `git commit`, `git push`, `git reset --hard`, or other history-rewriting commands. Read-only git (`status`, `diff`, `log`, `show`, `blame`) is fine.
3. **Production data:** `data/` is git-ignored, so it is not recoverable from git. For experimental backtests or multi-year downloads, always pass `--tag` / `--out-file` so the default `*_2026.*` datasets and reports are not overwritten. Never delete or rewrite `data/active_position*.json` (per-strategy live state, e.g. `active_position_strategy_1.json`) or `data/live_trades.csv`.
4. **Ask before major changes:** Confirm with the user before any change that affects live order execution (`order_manager.py`, `session_manager.py` watchdog/exits, `strike_selector.py`), risk limits, broker auth (`kite_auth.py`, `scripts/auto_login.py`), enabling a strategy, or production `settings.yml` values.
5. **No network side effects in tests:** Tests must mock Kite, Discord, and Firestore. Never call real broker or webhook endpoints during development.

---

## 4. Development Workflow

### Environment
- Python 3.10+ (the local venv is `venv/`). Use `venv/bin/python` (macOS/Linux/Pi) or `.\venv\Scripts\python.exe` (Windows).
- Run everything **from the repo root**. Tests and scripts use relative paths such as `config/settings.yml` and `data/`.
- Install dependencies: `venv/bin/pip install -r requirements.txt`

### Mandatory Test Gate
After **any** edit to `src/`, `config/`, `scripts/`, or `tests/`, run the full suite and make sure it passes:
```bash
venv/bin/python -m pytest tests/ -q
```
Gotchas:
- Several tests (`test_settings_yaml.py`, `test_session_manager.py`) load the **real** `config/settings.yml`. If you change a production value, update those assertions. Prefer reading expected values from config over hardcoding times.
- `SessionManager` exposes the first portfolio slot's order manager as `_order_mgr`. That slot's `eod_exit_time` (not the global one) drives the watchdog.
- Time-dependent tests patch `src.session_manager.datetime` and use `IST` (`Asia/Kolkata`) tz-aware datetimes. Always keep datetimes tz-aware in IST.

### Conventions
- `from __future__ import annotations`, type hints, and a module docstring header (`"""\nsrc/x.py\n===\n..."""`) in every module.
- Use the `logging` module (`logging.getLogger(__name__)`), never `print`, in `src/`. Scripts may print reports.
- Scripts add the repo root to `sys.path` and import from `src.` / `config.`.

### Keep Docs in Sync
When CLI flags, `config/settings.yml` keys, or core strategy/runtime behaviour change, update [`README.md`](README.md) and the relevant `docs/` file:
- [`docs/STRATEGY#1.md`](docs/STRATEGY%231.md), [`docs/STRATEGY#2.md`](docs/STRATEGY%232.md), [`docs/STRATEGY#3.md`](docs/STRATEGY%233.md), [`docs/STRATEGY#4.md`](docs/STRATEGY%234.md), [`docs/STRATEGY#5.md`](docs/STRATEGY%235.md), and [`docs/STRATEGY#6.md`](docs/STRATEGY%236.md), [`docs/STRATEGY#7.md`](docs/STRATEGY%237.md), and [`docs/STRATEGY#8.md`](docs/STRATEGY%238.md): per-strategy rules
- [`docs/REQUIREMENT.MD`](docs/REQUIREMENT.MD): original requirements
- [`docs/improvements.md`](docs/improvements.md): roadmap and status

---

## 5. Backtesting & Historical Data

All of these need a valid Kite token only for **fetching** data. Backtests run offline on CSVs in `data/`.

- **Fetch historical candles** (needs `.env` credentials, so ask the user first):
  ```bash
  venv/bin/python scripts/fetch_historical.py --interval 5minute --start-date 2021-11-15 --end-date 2026-11-29 --out-file data/nifty_5minute_5yr.csv
  ```
- **Portfolio backtest** (main research tool; respects `enabled` and `sizing.mode`):
  ```bash
  venv/bin/python scripts/run_portfolio_backtest.py                       # all enabled strategies, data/nifty_5minute_2026.csv
  venv/bin/python scripts/run_portfolio_backtest.py --strategy strategy_2 --tag s2_test
  venv/bin/python scripts/run_portfolio_backtest.py --data-file data/nifty_5minute_from2020.csv \
      --tf-data 3:data/nifty_3minute_from2020.csv --start-date 2021-01-01 --tag from2020
  ```
  Flags: `--data-file`, `--tf-data TF:PATH` (repeatable), `--start-date`, `--end-date`, `--strategy`, `--leg {BOTH,CE,PE}`, `--compounding`, `--shared-wallet`, `--initial-capital`, `--alloc-pct`, `--max-lots`, `--slippage-pct`, `--tag` (default `2026`; **always set a custom tag for experiments**).
  Outputs: `data/portfolio_backtest_trades_<tag>.csv` and `data/portfolio_backtest_report_<tag>.html`.
  `--shared-wallet` replays all strategies' trades in time order against **one cash pool**. Each open position locks `premium × qty` until it exits, entries are sized from free cash (dynamic lots with `--compounding`, else `sizing.base_lots`), and unaffordable trades are skipped and logged to `data/portfolio_backtest_skipped_<tag>.csv`. Prefer it over plain `--compounding`, which sizes overlapping trades as if each had the full equity and processes them in exit order (look-ahead).
  **Shared wallet ≠ compounding:** `--shared-wallet` alone trades `sizing.base_lots` (1 lot) from one cash pool. Add `--compounding` only when dynamic lot sizing is explicitly requested.
  SENSEX strategies (`params.underlying: SENSEX`, i.e. `strategy_7` and `strategy_8`) are replayed on `data/sensex_5minute_from2020.csv` (BS-priced, per-trade lot size, BSE charges) only with `--shared-wallet`; otherwise they are skipped with a note. They never run on NIFTY candles. Standalone: `scripts/run_sensex_backtest.py [--strategy strategy_8]`; fetch data with `scripts/fetch_historical.py --token 265`.
  **Charges are always included and shown:** every P&L figure is net of brokerage, STT, exchange, SEBI, stamp duty, GST (`PositionSizer.calculate_options_charges`) and slippage (`backtest.slippage_pct` in `settings.yml`, default **0.5% of premium per side**; `--slippage-pct` overrides, and `--slippage-pct 0` falls back to 1 pt round trip). The trade CSV carries `gross_pnl`, `fixed_charges`, `fixed_slippage` and per-component `chg_*` columns (`dyn_chg_*` for dynamic quantities). Each HTML report has a "Charges & Costs" section, and the console summary prints the breakdown. Keep both when changing the report or backtest.
- **Other research scripts:** `backtest_delta_selection.py` (delta strike comparison), `run_range_breakout_backtest.py` / `run_range_breakout_short_backtest.py` (10-min range breakout), `run_positional_backtest.py`, `run_banknifty_backtest.py`, `compare_timeframes.py`, `compare_nifty_banknifty.py`, `generate_html_report.py --csv … --output …`.
- **Ops helpers:** `check_market_holiday.py` (NSE calendar), `auto_login.py` / `refresh_token.py` (daily token, which touches `.env`, so ask first), `backfill_candles.py`.

---

## 6. Repository Map

```
main.py                 entry point
config/settings.py      pydantic Settings + StrategyConfig; parses settings.yml
config/settings.yml     ALL tunables (single source of truth)
src/                    runtime engine (see §1)
src/strategies/         portfolio strategy plugins (see §1)
scripts/                backtests, data fetch, auth, ops CLIs
tests/                  pytest suite (mocks Kite/Discord/Firestore)
docs/                   strategy specs, requirements, roadmap
pine/                   original TradingView Pine Script (reference only)
deploy/                 systemd units + Pi setup (do not edit without approval)
data/, logs/            git-ignored runtime data, datasets, reports, state
```
