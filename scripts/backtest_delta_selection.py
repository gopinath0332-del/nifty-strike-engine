"""
scripts/backtest_delta_selection.py
==================================
Backtests delta-based strike selection (0.50 to 0.70) vs. the current
1%-of-spot premium target baseline on NIFTY 50 5-minute historical data.

Uses Black-Scholes option pricing (src/greeks.py) to realistically model:
  - Strike rounding to 50-pt NIFTY intervals
  - Entry & exit option premiums (capturing delta, gamma, and theta decay)
  - NSE options buying charges & round-trip slippage
  - Both Fixed 1-Lot (65 qty) and Capital-Compounding Dynamic Lot sizing
    (using actual entry premium per lot rather than hardcoded 1% of spot).
"""

from __future__ import annotations

import os
import sys
from datetime import date, datetime, time, timedelta
from typing import Any

import numpy as np
import pandas as pd

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings
from src.greeks import DEFAULT_RISK_FREE_RATE, bs_delta, bs_price
from src.indicators import apply_all
from src.position_sizer import PositionSizer
from src.signal_engine import SignalEngine
from src.strike_selector import nearest_strike


def get_target_expiry_date(d: date, roll_if_today: bool = True) -> date:
    """Nearest weekly Thursday expiry; rolls to next Thursday if d is Thursday."""
    days_to_thursday = (3 - d.weekday()) % 7
    if days_to_thursday == 0 and roll_if_today:
        days_to_thursday = 7
    return d + timedelta(days=days_to_thursday)


def time_to_expiry_years(dt: datetime, expiry_d: date) -> float:
    """Time to expiry (15:30 IST on expiry_d) in years, floored at 1 minute."""
    expiry_dt = datetime.combine(expiry_d, time(15, 30))
    naive_dt = dt.replace(tzinfo=None)
    secs = max(60.0, (expiry_dt - naive_dt).total_seconds())
    return secs / (365.25 * 24.0 * 3600.0)


def extract_spot_trades(cfg: Any) -> pd.DataFrame:
    """Run SignalEngine on historical candles to get exact entry/exit spot events."""
    interval_str = f"{cfg.candle_interval_minutes}minute" if cfg.candle_interval_minutes != 3 else "3min"
    data_file = os.path.join(os.path.dirname(__file__), "..", "data", f"nifty_{interval_str}_2026.csv")
    if not os.path.exists(data_file):
        raise FileNotFoundError(f"Data file not found: {data_file}")

    df = pd.read_csv(data_file)
    df["datetime"] = pd.to_datetime(df["date"])
    df["date"] = df["datetime"].dt.date

    df = apply_all(
        df,
        st_atr_period=cfg.st_atr_period,
        st_factor=cfg.st_factor,
        st_buffer_points=cfg.st_buffer_points,
        rsi_length=cfg.rsi_length,
        bb_length=cfg.bb_length,
        bb_mult=cfg.bb_mult,
    )

    eval_df = df[df["date"] >= date(2026, 1, 1)].copy().reset_index(drop=True)

    engine = SignalEngine(
        entry_cutoff=time(*cfg.entry_cutoff_hhmm),
        eod_exit=time(*cfg.eod_exit_hhmm),
        skip_first_candle=getattr(cfg, "skip_first_candle", False),
        rsi_overbought=cfg.rsi_overbought,
        rsi_oversold=cfg.rsi_oversold,
    )

    class MockCandle:
        def __init__(self, row: pd.Series) -> None:
            self.open = row["open"]
            self.high = row["high"]
            self.low = row["low"]
            self.close = row["close"]
            self.volume = row["volume"]
            self.timestamp = row["datetime"].replace(tzinfo=IST)

    trades: list[dict[str, Any]] = []
    current_trade: dict[str, Any] | None = None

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

        if (signal.exit_ce or signal.exit_pe) and current_trade is not None:
            current_trade["exit_time"] = candle_dt
            current_trade["exit_spot"] = float(row["close"])
            current_trade["exit_reason"] = signal.exit_reason
            current_trade["holding_bars"] = idx - current_trade["entry_bar_idx"]
            trades.append(current_trade)
            engine.on_exit_filled()
            current_trade = None

        elif signal.ce_entry and current_trade is None:
            current_trade = {
                "date": row["date"],
                "option_type": "CE",
                "entry_time": candle_dt,
                "entry_spot": float(row["close"]),
                "entry_bar_idx": idx,
            }
            engine.on_entry_filled("CE")

        elif signal.pe_entry and current_trade is None:
            current_trade = {
                "date": row["date"],
                "option_type": "PE",
                "entry_time": candle_dt,
                "entry_spot": float(row["close"]),
                "entry_bar_idx": idx,
            }
            engine.on_entry_filled("PE")

    return pd.DataFrame(trades)


def select_strike_for_trade(
    spot: float,
    T: float,
    is_call: bool,
    iv: float,
    mode: str,
    target_delta: float | None = None,
) -> tuple[int, float, float]:
    """
    Returns (strike, entry_premium, entry_abs_delta).
    mode='1pct_prem' selects strike whose BS price is closest to spot * 0.01.
    mode='delta'     selects strike whose |bs_delta| is closest to target_delta.
    """
    atm = nearest_strike(spot, 50)
    candidates = [atm + offset for offset in range(-1500, 1550, 50)]
    r = DEFAULT_RISK_FREE_RATE

    best_strike = atm
    best_diff = float("inf")
    best_prem = 0.0
    best_delta = 0.5

    target_prem = spot * 0.01

    for k in candidates:
        prem = bs_price(spot, k, T, r, iv, is_call)
        d = abs(bs_delta(spot, k, T, r, iv, is_call))
        if mode == "1pct_prem":
            diff = abs(prem - target_prem)
        else:
            diff = abs(d - float(target_delta))

        if diff < best_diff:
            best_diff = diff
            best_strike = k
            best_prem = prem
            best_delta = d

    return best_strike, max(0.05, best_prem), best_delta


def simulate_variant(
    spot_trades: pd.DataFrame,
    label: str,
    mode: str,
    target_delta: float | None,
    iv: float = 0.14,
    initial_capital: float = 100000.0,
    alloc_pct: float = 0.35,
    max_lots: int = 10,
    slippage_pts: float = 1.0,
    lot_size: int = 65,
) -> dict[str, Any]:
    """Simulate a single strike-selection variant with realistic BS pricing & charges."""
    sizer = PositionSizer(units_per_lot=lot_size)
    r = DEFAULT_RISK_FREE_RATE

    running_equity = initial_capital
    peak_dyn_equity = initial_capital
    max_dyn_dd_inr = 0.0
    max_dyn_dd_pct = 0.0

    fixed_equity = initial_capital
    peak_fixed_equity = initial_capital
    max_fixed_dd_inr = 0.0

    records: list[dict[str, Any]] = []

    for _, tr in spot_trades.iterrows():
        is_call = tr["option_type"] == "CE"
        entry_dt = tr["entry_time"]
        exit_dt = tr["exit_time"]
        entry_spot = tr["entry_spot"]
        exit_spot = tr["exit_spot"]

        expiry_d = get_target_expiry_date(tr["date"], roll_if_today=True)
        T_entry = time_to_expiry_years(entry_dt, expiry_d)
        T_exit = time_to_expiry_years(exit_dt, expiry_d)

        strike, entry_prem, entry_delta = select_strike_for_trade(
            entry_spot, T_entry, is_call, iv, mode, target_delta
        )
        exit_prem = max(0.05, bs_price(exit_spot, strike, T_exit, r, iv, is_call))
        opt_pts = exit_prem - entry_prem

        # Fixed 1-lot
        f_gross = opt_pts * lot_size
        f_chg = sizer.calculate_options_charges(entry_prem * lot_size, exit_prem * lot_size)["total"]
        f_slip = slippage_pts * lot_size
        f_net = f_gross - f_chg - f_slip

        fixed_equity += f_net
        peak_fixed_equity = max(peak_fixed_equity, fixed_equity)
        max_fixed_dd_inr = max(max_fixed_dd_inr, peak_fixed_equity - fixed_equity)

        # Dynamic compounding using ACTUAL entry_prem
        est_lot_cost = entry_prem * lot_size
        lots = int((running_equity * alloc_pct) // est_lot_cost) if est_lot_cost > 0 else 1
        lots = max(1, min(max_lots, lots))
        qty = lots * lot_size

        d_gross = opt_pts * qty
        d_chg = sizer.calculate_options_charges(entry_prem * qty, exit_prem * qty)["total"]
        d_slip = slippage_pts * qty
        d_net = d_gross - d_chg - d_slip

        running_equity += d_net
        peak_dyn_equity = max(peak_dyn_equity, running_equity)
        dd_inr = peak_dyn_equity - running_equity
        dd_pct = (dd_inr / peak_dyn_equity * 100.0) if peak_dyn_equity > 0 else 0.0
        max_dyn_dd_inr = max(max_dyn_dd_inr, dd_inr)
        max_dyn_dd_pct = max(max_dyn_dd_pct, dd_pct)

        records.append({
            "option_type": tr["option_type"],
            "entry_prem": entry_prem,
            "exit_prem": exit_prem,
            "entry_delta": entry_delta,
            "opt_pts": opt_pts,
            "f_gross": f_gross,
            "f_net": f_net,
            "d_net": d_net,
            "lots": lots,
        })

    res_df = pd.DataFrame(records)
    wins = res_df[res_df["f_net"] > 0]
    losses = res_df[res_df["f_net"] <= 0]
    gross_win = wins["f_net"].sum()
    gross_loss = abs(losses["f_net"].sum())
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else np.nan

    fixed_net_pnl = res_df["f_net"].sum()
    dyn_net_pnl = res_df["d_net"].sum()
    calmar_fixed = round(fixed_net_pnl / max_fixed_dd_inr, 2) if max_fixed_dd_inr > 0 else np.nan
    calmar_dyn = round((dyn_net_pnl / initial_capital * 100.0) / max_dyn_dd_pct, 2) if max_dyn_dd_pct > 0 else np.nan

    return {
        "label": label,
        "trades": len(res_df),
        "win_rate": round((len(wins) / len(res_df)) * 100.0, 1),
        "profit_factor": pf,
        "avg_delta": round(res_df["entry_delta"].mean(), 3),
        "avg_prem": round(res_df["entry_prem"].mean(), 1),
        "avg_lot_cost": round(res_df["entry_prem"].mean() * lot_size, 0),
        "fixed_gross": round(res_df["f_gross"].sum(), 2),
        "fixed_net": round(fixed_net_pnl, 2),
        "avg_trade_net": round(res_df["f_net"].mean(), 2),
        "fixed_max_dd": round(max_fixed_dd_inr, 2),
        "fixed_ret_dd": calmar_fixed,
        "dyn_net": round(dyn_net_pnl, 2),
        "dyn_final_eq": round(running_equity, 2),
        "dyn_max_dd_pct": round(max_dyn_dd_pct, 2),
        "dyn_ret_dd": calmar_dyn,
        "avg_lots": round(res_df["lots"].mean(), 2),
        "max_lots": int(res_df["lots"].max()),
        "ce_net": round(res_df[res_df["option_type"] == "CE"]["f_net"].sum(), 2),
        "pe_net": round(res_df[res_df["option_type"] == "PE"]["f_net"].sum(), 2),
    }


def main() -> None:
    cfg = get_settings()
    spot_trades = extract_spot_trades(cfg)
    print(
        f"Extracted {len(spot_trades)} trades "
        f"(CE: {(spot_trades['option_type']=='CE').sum()}, PE: {(spot_trades['option_type']=='PE').sum()}) "
        f"from {spot_trades['date'].min()} to {spot_trades['date'].max()} "
        f"on {cfg.candle_interval_minutes}-min candles.\n"
    )

    variants = [
        ("1% Prem Target (Current)", "1pct_prem", None),
        ("Delta 0.50 (ATM)", "delta", 0.50),
        ("Delta 0.55", "delta", 0.55),
        ("Delta 0.60", "delta", 0.60),
        ("Delta 0.65", "delta", 0.65),
        ("Delta 0.70 (ITM)", "delta", 0.70),
    ]

    for iv in (0.14, 0.12, 0.18):
        print("=" * 118)
        print(f"  STRIKE SELECTION COMPARISON @ IV = {iv*100:.0f}% | Lot Size = {cfg.lot_size} | Slippage = 1.0 pt + NSE Charges")
        print("=" * 118)
        rows = [
            simulate_variant(spot_trades, label, mode, td, iv=iv, lot_size=cfg.lot_size)
            for label, mode, td in variants
        ]
        summary = pd.DataFrame(rows)
        cols = [
            "label", "avg_delta", "avg_prem", "win_rate", "profit_factor",
            "fixed_net", "fixed_max_dd", "fixed_ret_dd",
            "dyn_net", "dyn_max_dd_pct", "avg_lots", "ce_net", "pe_net"
        ]
        print(summary[cols].to_string(index=False))
        print()


if __name__ == "__main__":
    main()
