# AGENTS.md — Nifty Strike Engine

Instructions for AI coding agents working in `d:\Workspace\nifty-strike-engine`.

---

## 1. Project Overview & Architecture

**Nifty Strike Engine** is an algorithmic options-buying engine for **NIFTY 50 Index Options (NFO)** written in Python using **Zerodha Kite Connect**, designed for headless production execution on a **Raspberry Pi 5** (`deploy/nifty-strike-engine.service`).

### Core Runtime Flow
1. [`main.py`](main.py) loads [`config/settings.py`](config/settings.py), initializes logging, and starts [`SessionManager`](src/session_manager.py).
2. [`SessionManager`](src/session_manager.py) checks NSE market hours/holidays ([`market_calendar.py`](src/market_calendar.py)), backfills warmup candles, and streams live ticks via Kite WebSocket.
3. [`CandleBuilder`](src/candle_builder.py) aggregates ticks into 5-minute OHLCV candles.
4. [`indicators.py`](src/indicators.py) computes Supertrend, RSI, Bollinger Bands, and Traditional Pivots (`apply_all`).
5. [`SignalEngine`](src/signal_engine.py) evaluates entry/exit state-machine rules (max 1 trade/day, CE or PE, never both).
6. [`StrikeSelector`](src/strike_selector.py) & [`greeks.py`](src/greeks.py) select the option contract (Black-Scholes `|Delta|` target or 1%-of-spot fallback, with Thursday expiry rollover).
7. [`OrderManager`](src/order_manager.py) & [`PositionSizer`](src/position_sizer.py) handle order placement/simulation, margin checks, and lot sizing.
8. [`StateManager`](src/state_manager.py) persists open position state for crash recovery; [`DiscordNotifier`](src/discord_notifier.py) and [`FirestoreService`](src/firestore_service.py) handle alerts and trade logging.

---

## 2. Configuration & Production Baseline

- **`config/settings.yml` is the single source of truth** for all strategy, indicator, timing, strike-selection, and sizing parameters.
- **Never hardcode** indicator periods, thresholds, lot sizes, or cutoff times in `src/` or `scripts/`. Always read from `Settings` (`get_settings()`).
- **Keep production values in `config/settings.yml`**. If you temporarily test alternative parameters for a backtest experiment, restore `config/settings.yml` to the production baseline immediately afterward.

### Production Baseline (`config/settings.yml`)
| Category | Parameter | Production Value |
|---|---|---|
| **Strategy** | `strategy.name` | `NIFTY_OPTIONS_BUY_V9` |
| **Trade** | `trade.lot_size` / `max_trades_per_day` / `product` | `65` / `1` / `"NRML"` |
| **Strike** | `strike_selection.mode` / `target_delta` | `DELTA` / `0.65` |
| **Supertrend** | `atr_period` / `factor` / `buffer_points` | `10` / `3.0` / `0.0` |
| **RSI** | `length` / `ce_threshold` / `pe_threshold` | `14` / `70` / `30` |
| **Bollinger Bands** | `length` / `multiplier` | `20` / `2.0` |
| **Timing (IST)** | `candle_interval_minutes` / `entry_cutoff_time` / `eod_exit_time` | `5` / `"14:45"` / `"15:20"` |
| **Timing Guards** | `enforce_market_hours` / `skip_first_candle` / `warmup_candles` | `true` / `true` / `250` |
| **Sizing** | `sizing.mode` | `FIXED` |

---

## 3. Safety & Autonomous ("Turbo Mode") Guardrails

1. **Live Trading Safety:** NEVER set `LIVE_ORDER_PLACEMENT=true`, and NEVER modify `.env`, `config/serviceAccountKey.json`, or anything under `deploy/` without explicit user approval.
2. **Git Policy:** NEVER run `git commit` or `git push`. Read-only git commands (`git status`, `git diff`, `git log`) are allowed.
3. **Preserve Production Data:** When running experimental backtests or downloading multi-year data, pass `--tag` / `--out-file` so default 2026 production datasets and reports are not overwritten.
4. **Ask Before Major Changes:** If a requested change impacts live order execution, risk limits, broker auth, or production `settings.yml` defaults, confirm with the user before applying.

---

## 4. Verification & Documentation Rules

- **Mandatory Test Gate:** After any edit to `src/`, `config/`, or `tests/`, run the full unit test suite and verify all tests pass:
  ```powershell
  python -m pytest tests/ -v
  ```
- **Keep Docs in Sync:** Whenever CLI flags, `config/settings.yml` keys, or core strategy/runtime behavior change, update [`README.md`](README.md) and relevant files in `docs/` (`docs/STRATEGY.md`, `docs/REQUIREMENT.MD`, `docs/improvements.md`) to match.

---

## 5. Backtesting & Historical Data Commands

Price data for backtests lives in the shared `../backtest-data/index-india/` folder (see its README). Backtest results, trade ledgers and state stay in `data/`.

- **Fetch Historical Candles:**
  ```powershell
  python scripts/fetch_historical.py --interval 5minute --start-date 2021-11-15 --end-date 2026-11-29 --out-file ../backtest-data/index-india/nifty_5minute_5yr.csv
  ```
- **Run Main V9 Backtest** (respects `sizing.mode` in `config/settings.yml`):
  ```powershell
  # Default (BOTH legs, 2026 dataset)
  python scripts/run_backtest.py

  # Single leg (CE or PE) on 5-year dataset
  python scripts/run_backtest.py --leg CE --data-file ../backtest-data/index-india/nifty_5minute_5yr.csv --start-date 2021-11-29 --tag 5yr
  ```
  Use `--compounding` to override `sizing.mode: FIXED` for dynamic lot-sizing experiments.
- **Other Research Scripts:**
  - `scripts/backtest_delta_selection.py` — Delta strike-selection comparison
  - `scripts/run_range_breakout_backtest.py` — 10-min range breakout (long)
  - `scripts/run_range_breakout_short_backtest.py` — 10-min range breakout (short)

## Shared backtest data (mandatory)

Market data for backtests is shared by all projects in `../backtest-data/`, next to this repo. Read `../backtest-data/README.md` before downloading or looking for price history. Save new downloads there with meaningful folder names and add a README row. Keep results, state and keys in this project, and never point a live bot at that folder.
