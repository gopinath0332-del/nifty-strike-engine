"""
scripts/run_range_breakout_backtest.py
======================================
Backtests the 10-minute NIFTY 50 Range Breakout + 25 EMA Trailing Stop-Loss
strategy on historical 10-minute candles from 2026-01-01 onwards.

Strategy Rules:
  - Underlying : NIFTY 50 (10-minute candles)
  - Range      : 09:35 AM - 10:35 AM IST (candles from 09:35 to 10:25 inclusive)
                 Range High = max(high), Range Low = min(low)
  - Indicator  : 25-period EMA on close
  - CE Entry   : Close > Range High AND Close > 25 EMA (after 10:35, before 14:45)
  - CE Exit    : Close < 25 EMA (25 EMA Trailing SL) OR EOD 15:00 IST
  - PE Entry   : Close < Range Low  AND Close < 25 EMA (after 10:35, before 14:45)
  - PE Exit    : Close > 25 EMA (25 EMA Trailing SL) OR EOD 15:00 IST
  - Same rules : Max 1 trade/day (CE or PE), entry cutoff 14:45 IST,
                 EOD hard exit 15:00 IST, same strike/contract selection & sizing.
"""

from __future__ import annotations

import os
import sys
from datetime import date, time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings
from src.formatting import inr, rs
from src.indicators import rsi as compute_rsi
from src.position_sizer import PositionSizer
from src.strike_selector import select_strike


RANGE_START = time(9, 35)
RANGE_END = time(10, 35)  # exclusive: candles 09:35, 09:45, 09:55, 10:05, 10:15, 10:25


def run_range_breakout_backtest(
    compounding: bool = True,
    initial_capital: float = 100000.0,
    alloc_pct: float = 0.35,
    max_lots: int = 10,
    slippage_pts: float = 1.0,
    include_charges: bool = True,
) -> None:
    cfg = get_settings()
    data_file = os.path.join(os.path.dirname(__file__), "..", "data", "nifty_10minute_2026.csv")

    if not os.path.exists(data_file):
        print(f"Data file not found at {data_file}. Run: python scripts/fetch_historical.py --interval 10minute")
        return

    print(f"Loading 10-minute NIFTY 50 data from {data_file}...")
    df = pd.read_csv(data_file)
    df["datetime"] = pd.to_datetime(df["date"])
    df["date"] = df["datetime"].dt.date
    df["time"] = df["datetime"].dt.time

    # Indicators (25 EMA on full series so 2025-12-22..2025-12-31 warms up EMA)
    df["ema_25"] = df["close"].ewm(span=25, adjust=False).mean()
    df = compute_rsi(df, length=cfg.rsi_length)

    backtest_start = date(2026, 1, 1)
    eval_df = df[df["date"] >= backtest_start].copy().reset_index(drop=True)

    entry_cutoff = time(*cfg.entry_cutoff_hhmm)
    eod_exit = time(*cfg.eod_exit_hhmm)

    print(
        f"Backtesting 10-min Range Breakout (09:35-10:35) from "
        f"{eval_df['date'].min()} to {eval_df['date'].max()} ({len(eval_df)} candles)..."
    )

    trades: list[dict] = []
    current_trade: dict | None = None
    current_day: date | None = None
    trade_today = 0
    range_high: float | None = None
    range_low: float | None = None

    # Precompute daily 09:35 - 10:35 range per date
    range_mask = (eval_df["time"] >= RANGE_START) & (eval_df["time"] < RANGE_END)
    daily_ranges = (
        eval_df[range_mask]
        .groupby("date")
        .agg(range_high=("high", "max"), range_low=("low", "min"), count=("close", "count"))
        .to_dict("index")
    )

    for idx, row in eval_df.iterrows():
        c_date = row["date"]
        c_time = row["time"]
        close = float(row["close"])
        ema_25 = float(row["ema_25"])
        candle_dt = row["datetime"]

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

        # Only evaluate exits/entries after range window closes (>= 10:35)
        if c_time < RANGE_END or range_high is None or range_low is None:
            continue

        # 1. Check Exit if in a position
        if current_trade is not None:
            exit_reason = ""
            if c_time >= eod_exit:
                exit_reason = f"EOD {eod_exit.strftime('%H:%M')} Exit"
            elif current_trade["option_type"] == "CE" and close < ema_25:
                exit_reason = "25 EMA Trailing SL"
            elif current_trade["option_type"] == "PE" and close > ema_25:
                exit_reason = "25 EMA Trailing SL"

            if exit_reason:
                spot_change = close - current_trade["entry_spot"]
                if current_trade["option_type"] == "PE":
                    spot_change = -spot_change

                delta = 0.50
                opt_pts = round(spot_change * delta, 2)
                pnl = round(opt_pts * cfg.lot_size, 2)

                current_trade["exit_time"] = candle_dt
                current_trade["exit_spot"] = close
                current_trade["exit_reason"] = exit_reason
                current_trade["spot_points"] = round(spot_change, 2)
                current_trade["opt_points"] = opt_pts
                current_trade["pnl"] = pnl
                current_trade["holding_bars"] = idx - current_trade["entry_bar_idx"]

                trades.append(current_trade)
                current_trade = None
                continue

        # 2. Check Entry (no open position, max 1 trade/day, before 14:45 cutoff)
        if current_trade is None and trade_today < cfg.max_trades_per_day and c_time < entry_cutoff:
            if close > range_high and close > ema_25:
                symbol = select_strike(close, "CE")
                current_trade = {
                    "date": c_date,
                    "option_type": "CE",
                    "symbol": symbol,
                    "entry_time": candle_dt,
                    "entry_spot": close,
                    "entry_bar_idx": idx,
                    "range_high": round(range_high, 2),
                    "range_low": round(range_low, 2),
                    "ema_25": round(ema_25, 2),
                    "rsi": round(float(row["rsi"]), 1) if pd.notna(row["rsi"]) else 50.0,
                }
                trade_today += 1
            elif close < range_low and close < ema_25:
                symbol = select_strike(close, "PE")
                current_trade = {
                    "date": c_date,
                    "option_type": "PE",
                    "symbol": symbol,
                    "entry_time": candle_dt,
                    "entry_spot": close,
                    "entry_bar_idx": idx,
                    "range_high": round(range_high, 2),
                    "range_low": round(range_low, 2),
                    "ema_25": round(ema_25, 2),
                    "rsi": round(float(row["rsi"]), 1) if pd.notna(row["rsi"]) else 50.0,
                }
                trade_today += 1

    trades_df = pd.DataFrame(trades)

    print("\n" + "=" * 70)
    print("  BACKTEST RESULTS: NIFTY 50 10-Min Range Breakout (09:35-10:35) + 25 EMA")
    print(f"  Period: {eval_df['date'].min()} to {eval_df['date'].max()}")
    print("=" * 70)

    if trades_df.empty:
        print("No trades generated during this period.")
        return

    total_trades = len(trades_df)
    ce_trades = len(trades_df[trades_df["option_type"] == "CE"])
    pe_trades = len(trades_df[trades_df["option_type"] == "PE"])
    winning_trades = len(trades_df[trades_df["pnl"] > 0])
    losing_trades = len(trades_df[trades_df["pnl"] <= 0])
    win_rate = (winning_trades / total_trades) * 100 if total_trades else 0

    total_pnl = trades_df["pnl"].sum()
    gross_profit = trades_df[trades_df["pnl"] > 0]["pnl"].sum()
    gross_loss = abs(trades_df[trades_df["pnl"] < 0]["pnl"].sum())
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss else np.nan

    avg_trade_pnl = trades_df["pnl"].mean()
    max_win = trades_df["pnl"].max()
    max_loss = trades_df["pnl"].min()

    trades_df["cum_pnl"] = trades_df["pnl"].cumsum()
    trades_df["peak"] = trades_df["cum_pnl"].cummax()
    trades_df["drawdown"] = trades_df["cum_pnl"] - trades_df["peak"]
    max_drawdown = abs(trades_df["drawdown"].min())
    exit_reasons = trades_df["exit_reason"].value_counts().to_dict()

    print(f"Total Trades         : {total_trades} (CE: {ce_trades}, PE: {pe_trades})")
    print(f"Winning Trades       : {winning_trades} ({win_rate:.1f}%)")
    print(f"Losing Trades        : {losing_trades} ({100 - win_rate:.1f}%)")
    print(f"Profit Factor        : {profit_factor}")
    print(f"Net P&L (1-Lot Gross): {rs(total_pnl, 2, sign=True)}")
    print(f"Avg Trade P&L        : {rs(avg_trade_pnl, 2, sign=True)}")
    print(f"Max Win (Single)     : {rs(max_win, 2, sign=True)}")
    print(f"Max Loss (Single)    : {rs(max_loss, 2, sign=True)}")
    print(f"Max Drawdown (Gross) : {rs(max_drawdown, 2)}")
    print(f"Exit Reasons         : {exit_reasons}")
    print("=" * 70)

    # Dynamic Position Sizing Simulation
    print("\n" + "=" * 70)
    print(f"  CAPITAL-COMPOUNDING DYNAMIC LOT SIMULATION (Initial: {rs(initial_capital, 0)}, Alloc: {alloc_pct*100:.0f}%)")
    print("=" * 70)
    sizer = PositionSizer(
        initial_capital=initial_capital if compounding else cfg.sizing_initial_capital,
        base_lots=cfg.sizing_base_lots,
        max_lots=max_lots if compounding else cfg.sizing_max_lots,
        profit_step_per_lot=cfg.sizing_profit_step_per_lot,
        min_trades_per_scale=cfg.sizing_min_trades_per_scale,
        step_down_dd_pct=cfg.sizing_step_down_dd_pct,
        units_per_lot=cfg.lot_size,
    )
    if compounding:
        sim_df, sz_metrics = sizer.simulate_compounding_backtest(
            trades_df,
            initial_capital=initial_capital,
            alloc_pct=alloc_pct,
            max_lots=max_lots,
            slippage_pts=slippage_pts,
            include_charges=include_charges,
        )
    else:
        sim_df, sz_metrics = sizer.simulate_backtest(trades_df)

    print(f"Starting Capital         : {rs(sz_metrics['initial_capital'], 2)}")
    if compounding:
        print(f"Fixed 1-Lot Gross P&L    : {rs(sz_metrics['fixed_gross_pnl'], 2, sign=True)} (Charges: -₹{inr(sz_metrics['fixed_charges'], 2)}, Slip: -₹{inr(sz_metrics['fixed_slippage'], 2)})")
    print(f"Fixed 1-Lot Net P&L      : {rs(sz_metrics['fixed_net_pnl'], 2, sign=True)} (Final Equity: {rs(sz_metrics['final_fixed_equity'], 2)})")
    if compounding:
        print(f"Dynamic Gross P&L        : {rs(sz_metrics['dynamic_gross_pnl'], 2, sign=True)} (Charges: -₹{inr(sz_metrics['dynamic_charges'], 2)}, Slip: -₹{inr(sz_metrics['dynamic_slippage'], 2)})")
    print(f"Dynamic Scaled Net P&L   : {rs(sz_metrics['dynamic_net_pnl'], 2, sign=True)} (Final Equity: {rs(sz_metrics['final_dynamic_equity'], 2)})")
    print(f"Net Profit Uplift        : {sz_metrics['pnl_uplift_pct']:+.1f}%")
    print(f"Fixed Max Drawdown (₹)   : {rs(sz_metrics['fixed_max_dd_inr'], 2)}")
    print(f"Dynamic Max Drawdown (₹) : {rs(sz_metrics['dynamic_max_dd_inr'], 2)} ({sz_metrics['dynamic_max_dd_pct']:.2f}% of peak equity)")
    print(f"Max Lots Reached         : {sz_metrics['max_lots_reached']} lot(s) ({sz_metrics['max_lots_reached'] * cfg.lot_size} units)")
    print("=" * 70)

    ledger_path = os.path.join(os.path.dirname(__file__), "..", "data", "range_breakout_10min_trades_2026.csv")
    report_path = os.path.join(os.path.dirname(__file__), "..", "data", "range_breakout_10min_report_2026.html")
    sim_df.to_csv(ledger_path, index=False)
    print(f"\nTrade ledger saved to: {ledger_path}")

    from scripts.generate_html_report import generate_report
    generate_report(csv_path=ledger_path, html_path=report_path, timeframe_label="10-min")

    # CE vs PE breakdown
    print("\nCE vs PE Breakdown (1-Lot Gross):")
    side_stats = sim_df.groupby("option_type").agg(
        trades=("pnl", "count"),
        win_rate=("pnl", lambda x: f"{(x > 0).mean() * 100:.1f}%"),
        gross_pnl=("pnl", "sum"),
        avg_pnl=("pnl", "mean"),
    )
    print(side_stats.to_string())

    # Monthly breakdown
    sim_df["month"] = pd.to_datetime(sim_df["date"]).dt.strftime("%Y-%m")
    monthly = sim_df.groupby("month").agg(
        trades=("pnl", "count"),
        win_rate=("pnl", lambda x: f"{(x > 0).mean() * 100:.1f}%"),
        fixed_pnl=("pnl", "sum"),
        dynamic_pnl=("dynamic_pnl", "sum"),
        avg_lots=("dynamic_lots", "mean"),
    )
    print("\nMonthly Performance Breakdown (Fixed Gross vs Dynamic Net):")
    print(monthly.to_string())


if __name__ == "__main__":
    run_range_breakout_backtest()
