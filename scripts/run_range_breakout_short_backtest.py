"""
scripts/run_range_breakout_short_backtest.py
============================================
Backtests the 10-minute NIFTY 50 Range Breakout Short Option strategy:
  - Underlying : NIFTY 50 (10-minute candles)
  - Range      : 09:35 AM - 10:35 AM IST (candles 09:35 .. 10:25 inclusive)
                 Range High = max(high), Range Low = min(low)
  - Indicator  : 25-period EMA on close
  - Bullish    : Close > Range High AND Close > 25 EMA -> SHORT ATM PE
  - Bearish    : Close < Range Low  AND Close < 25 EMA -> SHORT ATM CE
  - Strike     : ATM (nearest 50)
  - Stoploss   : Fixed 45% SL on shorted option premium (checked intrabar on adverse high/low)
  - Trail Exit : Close < 25 EMA exits Short PE; Close > 25 EMA exits Short CE
  - Same rules : Max 1 trade/day, entry cutoff 14:45 IST, EOD hard exit 15:00 IST.

Note: Uses NIFTY 50 spot 10-min candles with Black-Scholes option pricing (src/greeks.py,
IV=14%, r=6.5%, weekly expiry via get_expiry_date: Tuesday from Sep 2025, Thursday before) since historical option
chain OHLC is not stored locally.
"""

from __future__ import annotations

import os
import sys
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings
from src.formatting import inr, rs
from src.greeks import DEFAULT_RISK_FREE_RATE, bs_price
from src.indicators import rsi as compute_rsi
from src.strike_selector import get_expiry_date, nearest_strike

RANGE_START = time(9, 35)
RANGE_END = time(10, 35)
DEFAULT_IV = 0.14  # 14% annualized IV baseline for NIFTY ATM weekly options
SL_PCT = 0.45      # 45% fixed stoploss on option premium


def get_target_expiry_date(d: date, roll_if_today: bool = True) -> date:
    """Nearest NIFTY weekly expiry on/after ``d`` (Tuesday from Sep 2025, Thursday before; holiday-adjusted)."""
    return get_expiry_date(as_of=d, roll_if_today=roll_if_today)


def time_to_expiry_years(dt: datetime, expiry_d: date) -> float:
    """Time to expiry (15:30 IST on expiry_d) in years, floored at 1 minute."""
    expiry_dt = datetime.combine(expiry_d, time(15, 30))
    naive_dt = dt.replace(tzinfo=None)
    secs = max(60.0, (expiry_dt - naive_dt).total_seconds())
    return secs / (365.0 * 24.0 * 3600.0)


def calc_short_option_charges(sell_prem: float, buy_prem: float, qty: int) -> float:
    """Zerodha F&O option selling statutory + brokerage charges in INR."""
    sell_val = sell_prem * qty
    buy_val = buy_prem * qty
    turnover = sell_val + buy_val

    brokerage = 40.0  # ₹20 sell + ₹20 buy
    stt = sell_val * 0.001  # 0.1% on sell side (options)
    exch_tx = turnover * 0.0003503  # NSE option tx charges
    sebi = turnover * 0.000001
    stamp = buy_val * 0.00003  # 0.003% on buy side
    gst = 0.18 * (brokerage + exch_tx + sebi)
    return round(brokerage + stt + exch_tx + sebi + stamp + gst, 2)


def run_short_backtest(
    slippage_pts: float = 1.0,
    include_charges: bool = True,
    iv: float = DEFAULT_IV,
) -> None:
    cfg = get_settings()
    data_file = os.path.join(os.path.dirname(__file__), "..", "data", "nifty_10minute_2026.csv")

    if not os.path.exists(data_file):
        print(f"Data file not found at {data_file}. Run: python scripts/fetch_historical.py --interval 10minute")
        return

    df = pd.read_csv(data_file)
    df["datetime"] = pd.to_datetime(df["date"])
    df["date"] = df["datetime"].dt.date
    df["time"] = df["datetime"].dt.time

    df["ema_25"] = df["close"].ewm(span=25, adjust=False).mean()
    df = compute_rsi(df, length=cfg.rsi_length)

    backtest_start = date(2026, 1, 1)
    eval_df = df[df["date"] >= backtest_start].copy().reset_index(drop=True)

    entry_cutoff = time(*cfg.entry_cutoff_hhmm)
    eod_exit = time(*cfg.eod_exit_hhmm)

    range_mask = (eval_df["time"] >= RANGE_START) & (eval_df["time"] < RANGE_END)
    daily_ranges = (
        eval_df[range_mask]
        .groupby("date")
        .agg(range_high=("high", "max"), range_low=("low", "min"), count=("close", "count"))
        .to_dict("index")
    )

    trades: list[dict] = []
    current_trade: dict | None = None
    current_day: date | None = None
    trade_today = 0
    range_high: float | None = None
    range_low: float | None = None

    for idx, row in eval_df.iterrows():
        c_date = row["date"]
        c_time = row["time"]
        high = float(row["high"])
        low = float(row["low"])
        close = float(row["close"])
        ema_25 = float(row["ema_25"])
        candle_dt = row["datetime"].to_pydatetime()

        if c_date != current_day:
            current_day = c_date
            trade_today = 0
            current_trade = None
            day_rng = daily_ranges.get(c_date)
            if day_rng and day_rng["count"] > 0:
                range_high = float(day_rng["range_high"])
                range_low = float(day_rng["range_low"])
            else:
                range_high = None
                range_low = None

        if c_time < RANGE_END or range_high is None or range_low is None:
            continue

        # 1. Check Exit if in a short position
        if current_trade is not None:
            is_call = current_trade["option_type"] == "CE"
            strike = current_trade["strike"]
            expiry_d = current_trade["expiry_date"]
            entry_prem = current_trade["entry_prem"]
            sl_prem = current_trade["sl_prem"]
            T = time_to_expiry_years(candle_dt, expiry_d)

            # Worst-case intrabar spot for short option: high for Short CE, low for Short PE
            adverse_spot = high if is_call else low
            adverse_prem = bs_price(adverse_spot, strike, T, DEFAULT_RISK_FREE_RATE, iv, is_call)
            close_prem = bs_price(close, strike, T, DEFAULT_RISK_FREE_RATE, iv, is_call)

            exit_reason = ""
            exit_prem = close_prem

            if adverse_prem >= sl_prem:
                exit_reason = "45% Fixed SL"
                exit_prem = sl_prem
            elif c_time >= eod_exit:
                exit_reason = f"EOD {eod_exit.strftime('%H:%M')} Exit"
            elif not is_call and close < ema_25:
                exit_reason = "25 EMA Trailing Exit"
            elif is_call and close > ema_25:
                exit_reason = "25 EMA Trailing Exit"

            if exit_reason:
                gross_opt_pts = round(entry_prem - exit_prem, 2)
                gross_pnl = round(gross_opt_pts * cfg.lot_size, 2)
                slip_inr = round(slippage_pts * cfg.lot_size, 2)
                charges_inr = calc_short_option_charges(entry_prem, exit_prem, cfg.lot_size) if include_charges else 0.0
                net_pnl = round(gross_pnl - slip_inr - charges_inr, 2)

                spot_move = close - current_trade["entry_spot"]
                if not is_call:
                    # Short PE benefits when spot rises; Short CE benefits when spot falls
                    favorable_spot = spot_move
                else:
                    favorable_spot = -spot_move

                current_trade["exit_time"] = candle_dt
                current_trade["exit_spot"] = close
                current_trade["exit_prem"] = round(exit_prem, 2)
                current_trade["exit_reason"] = exit_reason
                current_trade["spot_points"] = round(favorable_spot, 2)
                current_trade["opt_points"] = gross_opt_pts
                current_trade["gross_pnl"] = gross_pnl
                current_trade["slippage"] = slip_inr
                current_trade["charges"] = charges_inr
                current_trade["pnl"] = net_pnl
                current_trade["holding_bars"] = idx - current_trade["entry_bar_idx"]

                trades.append(current_trade)
                current_trade = None
                continue

        # 2. Check Entry (1 trade/day, before 14:45)
        if current_trade is None and trade_today == 0 and c_time < entry_cutoff:
            opt_type = None
            if close > range_high and close > ema_25:
                opt_type = "PE"  # Bullish -> Short ATM Put
            elif close < range_low and close < ema_25:
                opt_type = "CE"  # Bearish -> Short ATM Call

            if opt_type is not None:
                is_call = opt_type == "CE"
                strike = nearest_strike(close, 50)
                expiry_d = get_target_expiry_date(c_date, roll_if_today=True)
                T = time_to_expiry_years(candle_dt, expiry_d)
                entry_prem = bs_price(close, strike, T, DEFAULT_RISK_FREE_RATE, iv, is_call)
                sl_prem = entry_prem * (1.0 + SL_PCT)
                symbol = f"NIFTY{expiry_d.strftime('%d%b%y').upper()}{strike}{opt_type}"

                current_trade = {
                    "date": c_date,
                    "side": "SHORT",
                    "option_type": opt_type,
                    "strike": strike,
                    "expiry_date": expiry_d,
                    "symbol": symbol,
                    "entry_time": candle_dt,
                    "entry_spot": close,
                    "entry_prem": round(entry_prem, 2),
                    "sl_prem": round(sl_prem, 2),
                    "entry_bar_idx": idx,
                    "range_high": round(range_high, 2),
                    "range_low": round(range_low, 2),
                    "ema_25": round(ema_25, 2),
                    "rsi": round(float(row["rsi"]), 1) if pd.notna(row["rsi"]) else 50.0,
                }
                trade_today = 1

    trades_df = pd.DataFrame(trades)

    print("\n" + "=" * 72)
    print("  BACKTEST: NIFTY 50 10-Min Range Breakout SHORT ATM (45% SL + 25 EMA)")
    print(f"  Period: {eval_df['date'].min()} to {eval_df['date'].max()} | Lot Size: {cfg.lot_size} | IV: {iv*100:.0f}%")
    print("=" * 72)

    if trades_df.empty:
        print("No trades generated.")
        return

    total_trades = len(trades_df)
    pe_trades = len(trades_df[trades_df["option_type"] == "PE"])
    ce_trades = len(trades_df[trades_df["option_type"] == "CE"])
    wins = len(trades_df[trades_df["pnl"] > 0])
    losses = len(trades_df[trades_df["pnl"] <= 0])
    win_rate = (wins / total_trades) * 100

    gross_total = trades_df["gross_pnl"].sum()
    total_charges = trades_df["charges"].sum()
    total_slip = trades_df["slippage"].sum()
    net_total = trades_df["pnl"].sum()

    gp = trades_df[trades_df["pnl"] > 0]["pnl"].sum()
    gl = abs(trades_df[trades_df["pnl"] < 0]["pnl"].sum())
    pf = round(gp / gl, 2) if gl else np.nan

    trades_df["cum_pnl"] = trades_df["pnl"].cumsum()
    trades_df["peak"] = trades_df["cum_pnl"].cummax()
    trades_df["dd"] = trades_df["cum_pnl"] - trades_df["peak"]
    max_dd = abs(trades_df["dd"].min())

    print(f"Total Trades         : {total_trades} (Short PE: {pe_trades}, Short CE: {ce_trades})")
    print(f"Winning Trades       : {wins} ({win_rate:.1f}%)")
    print(f"Losing Trades        : {losses} ({100 - win_rate:.1f}%)")
    print(f"Profit Factor (Net)  : {pf}")
    print(f"1-Lot Gross P&L      : {rs(gross_total, 2, sign=True)}")
    print(f"Charges & Slippage   : -₹{inr(total_charges, 2)} charges | -₹{inr(total_slip, 2)} slip")
    print(f"1-Lot Net P&L        : {rs(net_total, 2, sign=True)}")
    print(f"Avg Net Trade P&L    : {rs(trades_df['pnl'].mean(), 2, sign=True)}")
    print(f"Max Win (Single)     : {rs(trades_df['pnl'].max(), 2, sign=True)}")
    print(f"Max Loss (Single)    : {rs(trades_df['pnl'].min(), 2, sign=True)}")
    print(f"Max Drawdown (Net)   : {rs(max_dd, 2)}")
    print(f"Exit Reasons         : {trades_df['exit_reason'].value_counts().to_dict()}")
    print("=" * 72)

    print("\nShort PE (Bullish) vs Short CE (Bearish) Breakdown (1-Lot Net):")
    side_stats = trades_df.groupby("option_type").agg(
        trades=("pnl", "count"),
        win_rate=("pnl", lambda x: f"{(x > 0).mean() * 100:.1f}%"),
        gross_pnl=("gross_pnl", "sum"),
        net_pnl=("pnl", "sum"),
        avg_net=("pnl", "mean"),
    )
    print(side_stats.to_string())

    trades_df["month"] = pd.to_datetime(trades_df["date"]).dt.strftime("%Y-%m")
    monthly = trades_df.groupby("month").agg(
        trades=("pnl", "count"),
        win_rate=("pnl", lambda x: f"{(x > 0).mean() * 100:.1f}%"),
        gross_pnl=("gross_pnl", "sum"),
        net_pnl=("pnl", "sum"),
    )
    print("\nMonthly Performance Breakdown (1-Lot):")
    print(monthly.to_string())

    ledger_path = os.path.join(os.path.dirname(__file__), "..", "data", "range_breakout_10min_short_trades_2026.csv")
    trades_df.to_csv(ledger_path, index=False)
    print(f"\nTrade ledger saved to: {ledger_path}")


if __name__ == "__main__":
    run_short_backtest()
