"""
scripts/run_positional_backtest.py
==================================
Backtests a POSITIONAL (overnight / multi-day) variant of NIFTY_OPTIONS_BUY_V9
on 15-minute NIFTY 50 candles.

Key Differences from Intraday V9:
  - Timeframe: 15-minute candles (resampled from 5-min 10yr data or native 15-min).
  - No 15:00 IST EOD force-close: positions stay open overnight/across days
    until Supertrend (10, 3) flips against the trade.
  - Entry conditions:
      CE: bull_trend AND rsi > rsi_overbought (70) AND close > r1 AND close > upper_bb
      PE: bear_trend AND rsi < rsi_oversold (30) AND close < s1 AND close < lower_bb
  - Exit condition:
      ST Flip Exit only (bear_trend exits CE; bull_trend exits PE).

Also runs Intraday 15-min (with 15:00 EOD exit) and theta-decay sensitivity
for a complete side-by-side comparison.
"""

from __future__ import annotations

import os
import sys
from datetime import date, time

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings
from src.indicators import apply_all
from src.position_sizer import PositionSizer
from src.signal_engine import SignalEngine
from src.strike_selector import select_strike


def load_15m_data(data_15m_path: str) -> pd.DataFrame:
    """Load exchange-fetched 15-min CSV directly."""
    df15 = pd.read_csv(data_15m_path)
    df15["datetime"] = pd.to_datetime(df15["date"])
    df15 = df15.drop_duplicates(subset=["datetime"]).sort_values("datetime").reset_index(drop=True)
    df15["date"] = df15["datetime"].dt.date
    return df15


def run_strategy(
    df: pd.DataFrame,
    start_date: date,
    positional: bool = True,
    delta: float = 0.50,
    theta_pts_per_night: float = 0.0,
    skip_first_candle: bool = True,
    entry_cutoff: time = time(23, 59),
    initial_capital: float = 100000.0,
    alloc_pct: float = 0.35,
    max_lots: int = 10,
    slippage_pts: float = 1.0,
    include_charges: bool = True,
) -> tuple[pd.DataFrame, dict]:
    cfg = get_settings()
    eval_df = df[df["date"] >= start_date].copy().reset_index(drop=True)

    eod_exit = time(23, 59) if positional else time(*cfg.eod_exit_hhmm)
    cutoff = entry_cutoff if positional else time(*cfg.entry_cutoff_hhmm)

    engine = SignalEngine(
        entry_cutoff=cutoff,
        eod_exit=eod_exit,
        skip_first_candle=skip_first_candle,
        rsi_overbought=cfg.rsi_overbought,
        rsi_oversold=cfg.rsi_oversold,
    )

    trades = []
    current_trade = None

    class MockCandle:
        def __init__(self, row):
            self.open = row["open"]
            self.high = row["high"]
            self.low = row["low"]
            self.close = row["close"]
            self.volume = row["volume"]
            self.timestamp = row["datetime"].replace(tzinfo=IST) if row["datetime"].tzinfo is None else row["datetime"].tz_convert(IST)

    for idx, row in eval_df.iterrows():
        candle = MockCandle(row)
        candle_dt = row["datetime"]
        indicators = {
            "bull_trend": bool(row["bull_trend"]),
            "bear_trend": bool(row["bear_trend"]),
            "rsi": float(row["rsi"]) if pd.notna(row["rsi"]) else None,
            "upper_bb": float(row["bb_upper"]) if pd.notna(row["bb_upper"]) else None,
            "lower_bb": float(row["bb_lower"]) if pd.notna(row["bb_lower"]) else None,
            "r1": float(row["r1"]) if pd.notna(row["r1"]) else None,
            "s1": float(row["s1"]) if pd.notna(row["s1"]) else None,
        }

        signal = engine.evaluate(candle, indicators)

        # Handle Exit
        if (signal.exit_ce or signal.exit_pe) and current_trade is not None:
            exit_price = row["close"]
            spot_change = exit_price - current_trade["entry_spot"]
            if current_trade["option_type"] == "PE":
                spot_change = -spot_change

            nights_held = (row["date"] - current_trade["date"]).days
            theta_drag = nights_held * theta_pts_per_night
            opt_pts = round(spot_change * delta - theta_drag, 2)
            pnl = round(opt_pts * cfg.lot_size, 2)

            current_trade["exit_time"] = candle_dt
            current_trade["exit_date"] = row["date"]
            current_trade["exit_spot"] = exit_price
            current_trade["exit_reason"] = signal.exit_reason
            current_trade["spot_points"] = round(spot_change, 2)
            current_trade["opt_points"] = opt_pts
            current_trade["pnl"] = pnl
            current_trade["holding_bars"] = idx - current_trade["entry_bar_idx"]
            current_trade["nights_held"] = nights_held
            current_trade["overnight"] = nights_held > 0

            trades.append(current_trade)
            engine.on_exit_filled()
            current_trade = None

        # Handle Entry
        elif signal.ce_entry and current_trade is None:
            symbol = select_strike(row["close"], "CE")
            current_trade = {
                "date": row["date"],
                "option_type": "CE",
                "symbol": symbol,
                "entry_time": candle_dt,
                "entry_spot": row["close"],
                "entry_bar_idx": idx,
                "rsi": round(row["rsi"], 1),
                "r1": round(row["r1"], 1),
                "upper_bb": round(row["bb_upper"], 1),
            }
            engine.on_entry_filled("CE")

        elif signal.pe_entry and current_trade is None:
            symbol = select_strike(row["close"], "PE")
            current_trade = {
                "date": row["date"],
                "option_type": "PE",
                "symbol": symbol,
                "entry_time": candle_dt,
                "entry_spot": row["close"],
                "entry_bar_idx": idx,
                "rsi": round(row["rsi"], 1),
                "s1": round(row["s1"], 1),
                "lower_bb": round(row["bb_lower"], 1),
            }
            engine.on_entry_filled("PE")

    trades_df = pd.DataFrame(trades)
    if trades_df.empty:
        return trades_df, {}

    sizer = PositionSizer(
        initial_capital=initial_capital,
        base_lots=cfg.sizing_base_lots,
        max_lots=max_lots,
        profit_step_per_lot=cfg.sizing_profit_step_per_lot,
        min_trades_per_scale=cfg.sizing_min_trades_per_scale,
        step_down_dd_pct=cfg.sizing_step_down_dd_pct,
        units_per_lot=cfg.lot_size,
    )
    sim_df, sz_metrics = sizer.simulate_compounding_backtest(
        trades_df,
        initial_capital=initial_capital,
        alloc_pct=alloc_pct,
        max_lots=max_lots,
        slippage_pts=slippage_pts,
        include_charges=include_charges,
    )
    return sim_df, sz_metrics


def summarize(name: str, sim_df: pd.DataFrame, sz_metrics: dict) -> dict:
    if sim_df.empty:
        return {"name": name, "trades": 0}
    total = len(sim_df)
    ce = len(sim_df[sim_df["option_type"] == "CE"])
    pe = len(sim_df[sim_df["option_type"] == "PE"])
    wins = len(sim_df[sim_df["pnl"] > 0])
    losses = len(sim_df[sim_df["pnl"] <= 0])
    win_rate = wins / total * 100
    gp = sim_df[sim_df["pnl"] > 0]["pnl"].sum()
    gl = abs(sim_df[sim_df["pnl"] < 0]["pnl"].sum())
    pf = round(gp / gl, 2) if gl > 0 else np.nan
    overnight_df = sim_df[sim_df["overnight"]]
    same_day_df = sim_df[~sim_df["overnight"]]
    return {
        "name": name,
        "trades": total,
        "ce": ce,
        "pe": pe,
        "win_rate": round(win_rate, 1),
        "pf": pf,
        "fixed_gross": round(sz_metrics["fixed_gross_pnl"], 2),
        "fixed_net": round(sz_metrics["fixed_net_pnl"], 2),
        "fixed_dd": round(sz_metrics["fixed_max_dd_inr"], 2),
        "dyn_net": round(sz_metrics["dynamic_net_pnl"], 2),
        "dyn_final_eq": round(sz_metrics["final_dynamic_equity"], 2),
        "dyn_dd_pct": round(sz_metrics["dynamic_max_dd_pct"], 2),
        "avg_pnl": round(sim_df["pnl"].mean(), 2),
        "max_win": round(sim_df["pnl"].max(), 2),
        "max_loss": round(sim_df["pnl"].min(), 2),
        "avg_bars": round(sim_df["holding_bars"].mean(), 1),
        "max_nights": int(sim_df["nights_held"].max()),
        "avg_nights": round(sim_df["nights_held"].mean(), 2),
        "overnight_trades": len(overnight_df),
        "overnight_wr": round((overnight_df["pnl"] > 0).mean() * 100, 1) if len(overnight_df) else 0.0,
        "overnight_pnl": round(overnight_df["pnl"].sum(), 2) if len(overnight_df) else 0.0,
        "sameday_trades": len(same_day_df),
        "sameday_pnl": round(same_day_df["pnl"].sum(), 2) if len(same_day_df) else 0.0,
        "exit_reasons": sim_df["exit_reason"].value_counts().to_dict(),
    }


def main():
    cfg = get_settings()
    data_10yr_15m = os.path.join(os.path.dirname(__file__), "..", "data", "nifty_15minute_10yr.csv")
    print(f"Loading exchange-fetched 10-year 15-min data from {data_10yr_15m}...")
    df15 = load_15m_data(data_10yr_15m)
    print(f"15-min dataset: {df15['date'].min()} to {df15['date'].max()} ({len(df15)} candles)")

    print("Calculating indicators (Supertrend 10/3, RSI 14, BB 20/2, Traditional Daily Pivots)...")
    df15 = apply_all(
        df15,
        st_atr_period=cfg.st_atr_period,
        st_factor=cfg.st_factor,
        st_buffer_points=cfg.st_buffer_points,
        rsi_length=cfg.rsi_length,
        bb_length=cfg.bb_length,
        bb_mult=cfg.bb_mult,
    )

    configs = [
        # (Label, start_date, positional, delta, theta_pts_per_night)
        ("2026 Positional 15m (Delta 0.50, 0 Theta)", date(2026, 1, 1), True, 0.50, 0.0),
        ("2026 Positional 15m (Delta 0.65, 0 Theta)", date(2026, 1, 1), True, 0.65, 0.0),
        ("2026 Positional 15m (Delta 0.65, -15pt/night Theta)", date(2026, 1, 1), True, 0.65, 15.0),
        ("2026 Intraday 15m (15:00 Exit, Delta 0.50)", date(2026, 1, 1), False, 0.50, 0.0),
        ("10Yr Positional 15m (Delta 0.50, 0 Theta)", date(2017, 1, 1), True, 0.50, 0.0),
        ("10Yr Positional 15m (Delta 0.65, 0 Theta)", date(2017, 1, 1), True, 0.65, 0.0),
        ("10Yr Positional 15m (Delta 0.65, -15pt/night Theta)", date(2017, 1, 1), True, 0.65, 15.0),
        ("10Yr Intraday 15m (15:00 Exit, Delta 0.50)", date(2017, 1, 1), False, 0.50, 0.0),
    ]

    results = []
    saved_dfs = {}
    for label, sdate, pos, dlt, theta in configs:
        sim_df, metrics = run_strategy(df15, start_date=sdate, positional=pos, delta=dlt, theta_pts_per_night=theta)
        results.append(summarize(label, sim_df, metrics))
        saved_dfs[label] = sim_df

    print("\n" + "=" * 110)
    print("  POSITIONAL 15-MIN BACKTEST SUMMARY")
    print("=" * 110)
    summary_df = pd.DataFrame(results)
    cols = ["name", "trades", "ce", "pe", "win_rate", "pf", "fixed_net", "fixed_dd", "dyn_net", "dyn_dd_pct", "avg_pnl", "max_nights", "overnight_trades", "overnight_pnl"]
    print(summary_df[cols].to_string(index=False))

    # Save primary 10-year and 2026 positional trade ledgers
    out_2026 = os.path.join(os.path.dirname(__file__), "..", "data", "positional_15m_trades_2026.csv")
    out_10yr = os.path.join(os.path.dirname(__file__), "..", "data", "positional_15m_trades_10yr.csv")
    saved_dfs["2026 Positional 15m (Delta 0.65, 0 Theta)"].to_csv(out_2026, index=False)
    saved_dfs["10Yr Positional 15m (Delta 0.65, 0 Theta)"].to_csv(out_10yr, index=False)
    print(f"\nSaved trade ledgers to:\n  {out_2026}\n  {out_10yr}")

    # Yearly breakdown for 10Yr Positional (Delta 0.65, 0 Theta & -15pt/night Theta)
    for key in ["10Yr Positional 15m (Delta 0.50, 0 Theta)", "10Yr Positional 15m (Delta 0.65, 0 Theta)", "10Yr Positional 15m (Delta 0.65, -15pt/night Theta)"]:
        df_k = saved_dfs[key].copy()
        df_k["year"] = pd.to_datetime(df_k["date"]).dt.year
        yr = df_k.groupby("year").agg(
            trades=("pnl", "count"),
            win_rate=("pnl", lambda x: f"{(x > 0).mean()*100:.1f}%"),
            fixed_net=("pnl", "sum"),
            ce_pnl=("pnl", lambda x: x[df_k.loc[x.index, "option_type"] == "CE"].sum()),
            pe_pnl=("pnl", lambda x: x[df_k.loc[x.index, "option_type"] == "PE"].sum()),
            avg_nights=("nights_held", "mean"),
        )
        print(f"\n--- Yearly Breakdown: {key} ---")
        print(yr.to_string())

    # Monthly breakdown for 2026 Positional (Delta 0.65, 0 Theta)
    df_26 = saved_dfs["2026 Positional 15m (Delta 0.65, 0 Theta)"].copy()
    df_26["month"] = pd.to_datetime(df_26["date"]).dt.strftime("%Y-%m")
    mo = df_26.groupby("month").agg(
        trades=("pnl", "count"),
        win_rate=("pnl", lambda x: f"{(x > 0).mean()*100:.1f}%"),
        fixed_net=("pnl", "sum"),
        dyn_net=("dynamic_pnl", "sum"),
        avg_nights=("nights_held", "mean"),
    )
    print("\n--- 2026 Monthly Breakdown (Delta 0.65, 0 Theta) ---")
    print(mo.to_string())


if __name__ == "__main__":
    main()
