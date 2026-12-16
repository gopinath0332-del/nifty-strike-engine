# Nifty Strike Engine

Algorithmic trading engine for **NIFTY 50 Options Buying** on a **5-minute timeframe** (configurable), converted from the TradingView Pine Script strategy *NIFTY Options Buying Strategy v9*.

Built with **Python**, **Zerodha Kite Connect**, and designed to run headlessly on a **Raspberry Pi 5** production server.

---

## Strategy Summary

| Parameter | Value |
|---|---|
| **Instrument** | NIFTY 50 Index Options (NFO) |
| **Strategy Type** | Options Buying only (CE / PE) |
| **Timeframe** | 5-minute candles (configured in `config/settings.yml`) |
| **Trade Frequency** | **Maximum 1 trade per day** (CE **or** PE, never both) |
| **Contract** | Nearest weekly expiry from the live Kite NFO instrument list (rolls to next expiry on expiry day) |
| **Lot Size** | Fixed **65 units** (1 contract) |
| **Strike Selection** | Black-Scholes target `\|Delta\| ≈ 0.65` (`DELTA` mode, default) or ATM ± 1% of spot (`PREMIUM` mode) |
| **Trailing Stop-Loss** | Supertrend flip (bear flip exits CE, bull flip exits PE) |
| **Hard EOD Exit** | **15:20 IST** for Strategy #1 (per-strategy `eod_exit_time`; all open positions force-closed) |
| **Entry Cutoff** | **14:45 IST** (no new entries after this time) |
| **Alerts** | Rich Discord webhook embeds for every event |

### Entry Conditions

```
# CE (Call) Entry
bull_trend AND rsi > 70 AND close > R1 AND close > upper_bb
AND no_open_position AND trades_today == 0 AND time < 14:45 IST

# PE (Put) Entry
bear_trend AND rsi < 30 AND close < S1 AND close < lower_bb
AND no_open_position AND trades_today == 0 AND time < 14:45 IST
```

The RSI levels `70` / `30` come from `indicators.rsi.overbought` / `indicators.rsi.oversold` in `config/settings.yml`. A strategy can override them with `params.rsi_overbought` / `params.rsi_oversold`.

---

## Project Structure

```
nifty-strike-engine/
├── AGENTS.md / CLAUDE.md         # Guidance for AI coding agents (start here)
├── main.py                       # Application entry point
├── requirements.txt / pytest.ini
├── .env.example                  # Secrets template (only secrets + LIVE gate live in .env)
├── config/
│   ├── settings.py               # Pydantic Settings + per-strategy StrategyConfig
│   └── settings.yml              # Single source of truth for all tunables & portfolio
├── src/
│   ├── session_manager.py        # Orchestrator, Kite WebSocket, session watchdog
│   ├── candle_builder.py         # Tick → N-minute OHLCV aggregator
│   ├── indicators.py             # Supertrend, RSI, BB, Pivots, etc.
│   ├── signal_engine.py          # Entry/exit state machine
│   ├── strike_selector.py        # Delta / premium strike + expiry selection
│   ├── greeks.py                 # Black-Scholes price & delta
│   ├── order_manager.py          # Kite REST orders + LIVE gate
│   ├── position_sizer.py         # FIXED / DYNAMIC lot sizing
│   ├── state_manager.py          # Crash-recovery position state
│   ├── market_calendar.py        # NSE trading days & holidays
│   ├── discord_notifier.py       # Discord embeds
│   ├── firestore_service.py      # Trade logging
│   ├── kite_auth.py / logger.py
│   └── strategies/               # Portfolio strategy plugins (base, registry, V9, Williams %R CE, Advanced PE, Momentum Breakout CE)
├── scripts/                      # Backtests, data fetch, auto-login, ops CLIs
├── tests/                        # pytest suite (broker/webhooks mocked)
├── docs/                         # STRATEGY#1-5.md, REQUIREMENT.MD, improvements.md
├── deploy/                       # systemd units & Pi setup
└── pine/                         # Original TradingView reference script
```

---

## Quick Start (Local / Development)

### 1. Prerequisites
- Python 3.10+
- Active Zerodha Kite Connect developer account

### 2. Install dependencies
```bash
python -m venv venv
# Linux / macOS / Raspberry Pi:
source venv/bin/activate
# Windows:
.\venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

### 3. Configure `.env`
```bash
cp .env.example .env
```
Fill in your credentials:
```dotenv
KITE_API_KEY=your_kite_api_key
KITE_API_SECRET=your_kite_api_secret
KITE_ACCESS_TOKEN=your_access_token   # see Token Refresh below
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
LIVE_ORDER_PLACEMENT=false            # start in SIMULATION mode
```

### 4. Run tests
```bash
python -m pytest tests/ -v
```

### 5. Morning Token Refresh Options

You have two choices for refreshing the daily token:

#### Option A: Zero-Touch Automated Login (Recommended)
Add your Zerodha credentials & TOTP secret to `.env`:
```dotenv
ZERODHA_USER_ID=your_client_id
ZERODHA_PASSWORD=your_password
ZERODHA_TOTP_SECRET=your_totp_secret_key
```
Then run:
```bash
python scripts/auto_login.py
```
This runs 100% headlessly, computes the 2FA code via `pyotp`, fetches the new token, writes it to `.env`, and sends a Discord alert.

#### Option B: Interactive Browser Refresh
```bash
python scripts/refresh_token.py
```
Follow the interactive prompt: open the URL, log in, paste the redirect URL.

### 6. Start the engine
```bash
python main.py
```

---

## Multi-Strategy Portfolio & Backtesting

The engine supports running multiple index options strategies (up to 7) as a single portfolio configured in `config/settings.yml` under `portfolio.strategies` (with `strategy_1` as the Base CE/PE Breakout strategy):

- **Enable/Disable Strategies:** Set `enabled: true` or `enabled: false` per strategy in `config/settings.yml` to include or exclude it in both live trading and portfolio backtesting.
- **Multi-Timeframe Support:** Each strategy specifies its own `timeframe_minutes` (e.g. `5`, `15`). `SessionManager` builds independent candle streams and evaluates strategies concurrently against a shared capital pool.
- **SENSEX strategy (#7):** a strategy sets `params.underlying: SENSEX` to trade BSE Sensex options (BFO) instead of NIFTY: its own index feed, candles and pivots, delta 0.50 strike selection (or `target_premium` with `strike_selection_mode: PREMIUM`), `lot_size` (initial; each entry re-reads the live BFO lot size), and `roll_if_expiry_day`. See `docs/STRATEGY#7.md`. Backtest: `python scripts/run_sensex_backtest.py` (data: `python scripts/fetch_historical.py --token 265 --interval 5minute --start-date 2020-01-01 --out-file data/sensex_5minute_from2020.csv`); in the portfolio backtest it needs `--shared-wallet`.
- **SENSEX narrow-CPR strategy (#8):** `strategy_8` reuses the #7 plumbing and adds `params.rsi_max`, `params.williams_r_length` / `williams_r_threshold` and `params.cpr_narrow_threshold` (all optional on the CE breakout class). Backtest: `python scripts/run_sensex_backtest.py --strategy strategy_8` (`--tsl 0.15,0.10` overrides trailing steps). See `docs/STRATEGY#8.md`.
- **Discord & Firestore:** Trade alerts and Firestore documents (`strategy_id`, `strategy_name`, `strategy_details`) clearly identify which strategy generated each trade.
- **Portfolio Backtest:**
  ```bash
  python scripts/run_portfolio_backtest.py
  python scripts/run_portfolio_backtest.py --data-file data/nifty_5minute_5yr.csv --start-date 2021-11-29 --tag 5yr

  # Costs: every P&L is net of brokerage, STT, exchange/SEBI fees, stamp duty, GST and slippage
  # (backtest.slippage_pct in settings.yml, default 0.5% of premium per side; override with --slippage-pct)

  # Single shared wallet: all strategies draw from one cash pool, open positions lock their premium
  python scripts/run_portfolio_backtest.py --shared-wallet --compounding \
      --data-file data/nifty_5minute_from2020.csv --tf-data 3:data/nifty_3minute_from2020.csv \
      --start-date 2020-01-01 --tag shared_wallet_from2020
  ```

### Portfolio Backtest Results & Capital Requirement

Run on 15 Dec 2026 with the 7 enabled strategies (#1–#5, #7, #8), one shared wallet, **fixed 1 lot per trade** (no compounding), ₹1,00,000 start. Every figure is net of charges and 0.5%/side slippage. SENSEX strategies (#7, #8) use Black-Scholes modelled option prices, not real fills.

```bash
python scripts/run_portfolio_backtest.py --shared-wallet \
    --data-file data/nifty_5minute_from2020.csv --tf-data 3:data/nifty_3minute_from2020.csv \
    --start-date 2020-01-01 --tag post_audit_sw_from2020
```

| Period 1 Jan 2020 – 11 Dec 2026 | |
|---|---|
| Trades | 2,182 (win rate 42.2%) |
| Gross P&L | +₹10,79,512 |
| Charges / slippage | −₹1,53,912 / −₹2,15,143 (34% of gross) |
| **Net P&L** | **+₹7,10,457** (₹1,00,000 → ₹8,10,457) |
| Max drawdown | ₹49,143 (25.4% from the ₹1,93,185 equity peak; ~49% of the ₹1 lakh start), Jun 2020 → Feb 2021 |
| Max concurrent positions | 6 (no trade skipped for lack of cash) |

| Strategy | Trades | Win rate | Net P&L |
|---|---|---|---|
| #1 Base CE/PE Breakout | 1,088 | 44.5% | +₹2,72,853 |
| #2 Williams %R CE | 54 | 48.1% | +₹41,819 |
| #3 Advanced PE-Only | 170 | 48.2% | +₹73,643 |
| #4 Momentum Breakout CE | 52 | 48.1% | +₹42,702 |
| #5 Gap Up Call | 153 | 41.2% | +₹23,725 |
| #7 Sensex CE | 447 | 34.7% | +₹1,56,640 |
| #8 Sensex Narrow-CPR CE | 218 | 39.4% | +₹99,075 |

**One strategy vs several strategies per day** (1,107 trading days, by entry date):

| Days with… | Days | Trades | Net P&L | Avg / day | Winning days |
|---|---|---|---|---|---|
| Only 1 strategy | 477 | 477 | −₹55,387 | −₹116 | 39.4% |
| 2 or more strategies | 630 | 1,705 | +₹7,65,844 | +₹1,216 | 47.9% |
| – 2 / 3 / 4 strategies | 331 / 205 / 56 | | +₹2,59,524 / +₹1,39,431 / +₹55,882 | | |
| – 5 / 6 strategies | 24 / 14 | | +₹1,14,546 / +₹1,96,461 | +₹4,773 / +₹14,033 | 58.3% / 85.7% |

Lone days are almost all Strategy #1 (468 days, −₹49,620); #2–#5 never trade alone. Lone days lost money in 5 of 7 years, multi-strategy days made money every year. The profit comes from a minority of strong trending days, so expect long flat or slightly losing stretches in between. This is **not a usable filter**: a "lone" day is only known after the close, and #1 actually does better when it enters first (598 trades, ₹295/trade) than after another strategy (490 trades, ₹197/trade).

**Capital needed (1 lot per trade, today's premiums).** Option buying needs only the premium, so size from two rupee figures, not from the 25%, which is just relative to a ₹1 lakh start:

| Need | Amount |
|---|---|
| Premium locked on the busiest day (up to 6 open positions, 2025 peak) | ~₹80,000 |
| Worst backtest drawdown, which can start on day one | ~₹50,000 |
| **Minimum** | **~₹1.3 lakh** |
| **Realistic**, allowing a drawdown ~1.5× the backtest worst, modelled SENSEX prices and live slippage/outages | **₹1.5–1.75 lakh** |

Average premium per trade has roughly doubled since 2020 (₹5,588 → ~₹12,500 in 2025–26), so use recent years. The same trades with a larger start give a smaller percentage drawdown: ₹1.5 lakh → 20.2%, ₹2 lakh → 16.8%. The percentage also depends on the start date: starting 1 Jan 2021 instead, the worst drop is a smaller ₹37,890 but 32.7%, because it hits early (₹1,16,045 peak in Apr 2021 → ₹78,155 in Jun 2021), before profits build a cushion. Recalculate if you add strategies, move to DYNAMIC sizing, lot sizes change, or the broker blocks extra margin on overnight NRML positions. These are backtest figures, not financial advice.

**Per-strategy lots.** In FIXED mode each strategy trades `portfolio.strategies[*].lots` lots (default and production value `1`). Raise it per strategy as the account grows, sizing each one so a stop-out loses about 1–2% of the account (lots × lot size × premium × SL%). Check the result with `scripts/run_portfolio_backtest.py --shared-wallet --tag <name>`, which replays each strategy's `lots` from one cash pool. The plain (non-shared-wallet) path ignores `lots` and prints a note. DYNAMIC mode ignores `lots`.

---

## Raspberry Pi 5 Production Deployment

The engine runs headlessly via systemd as user **`pi`** from **`/home/pi/nifty-strike-engine`**, using the virtualenv inside the repo (`venv/`). All three units in `deploy/` use these paths. If your Pi uses a different user or location, edit `User=`, `WorkingDirectory=`, `ExecStart=` and `EnvironmentFile=` in the unit files before installing them.

### Step 1 — Setup on Pi
Run these as the `pi` user (not with `sudo`), so the files are owned by the user the service runs as.
```bash
# Update packages
sudo apt update && sudo apt install -y python3-venv git

# Clone / copy project to /home/pi/nifty-strike-engine
git clone <your-repo> /home/pi/nifty-strike-engine
cd /home/pi/nifty-strike-engine

# Create virtualenv inside the repo (the service runs venv/bin/python)
python3 -m venv venv
venv/bin/pip install --upgrade pip
venv/bin/pip install -r requirements.txt

# Install Playwright Headless Chromium & system dependencies for Zero-Touch Morning Login
venv/bin/playwright install chromium
sudo venv/bin/playwright install-deps chromium   # system packages need root

# Configure .env (read by the service via EnvironmentFile=)
cp .env.example .env
chmod 600 .env
nano .env   # fill in your credentials
```

### Step 2 — Install systemd service
```bash
sudo cp deploy/nifty-strike-engine.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable nifty-strike-engine
```

### Step 3 — Service commands
```bash
# Start the bot
sudo systemctl start nifty-strike-engine

# Check status
sudo systemctl status nifty-strike-engine

# Live log stream
sudo journalctl -u nifty-strike-engine -f

# Stop the bot
sudo systemctl stop nifty-strike-engine
```

### Step 4 — Set Up Morning 08:50 AM Automated Login
Enable the systemd timer so the Raspberry Pi wakes up every weekday morning at 08:50 AM IST, logs in using `pyotp`, refreshes the token, restarts the engine service, and pings your Discord:

```bash
# Copy timer and service
sudo cp deploy/nifty-auto-login.service /etc/systemd/system/
sudo cp deploy/nifty-auto-login.timer /etc/systemd/system/
sudo systemctl daemon-reload

# Enable and start the timer
sudo systemctl enable --now nifty-auto-login.timer

# Verify timer is scheduled
sudo systemctl list-timers nifty-auto-login.timer
```

Now you don't have to touch anything while playing badminton—the bot logs in and starts itself before market open!

---

## Safety Controls

| Control | Description |
|---|---|
| `LIVE_ORDER_PLACEMENT=false` | Default mode. All indicators, signals, and Discord alerts run in real-time, but **zero orders are sent to the exchange**. |
| `max_trades_per_day: 1` (per strategy in `portfolio.strategies`) | Hard stop after this many **filled trades** per strategy per day (CE or PE). At 1, no re-entry that day, even if conditions match again. |
| `timing.entry_cutoff_time: "14:45"` | No new trades entered after 14:45 IST to avoid late-day chop. |
| `timing.eod_exit_time: "15:20"` | Mandatory hard exit — all open positions force-closed at the strategy's EOD time (15:20 IST for Strategy #1, 15:10 for Strategy #2), enforced by a background watchdog that keeps running (over the REST API) even if the live WebSocket feed is lost for good. |
| Expiry Auto-Roll | If today is the weekly expiry day (per the Kite instrument list), automatically trades **the next expiry's contract** to avoid last-hour expiry zeroing risk. |
