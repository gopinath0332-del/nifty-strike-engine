"""
scripts/run_portfolio_backtest.py
=================================
Runs a portfolio-level backtest across all enabled strategies configured under
``portfolio.strategies`` in ``config/settings.yml``.

Features:
  - Respects ``enabled: true/false`` per strategy in ``config/settings.yml``.
  - Supports multi-timeframe strategies (resamples base OHLCV data to each
    strategy's ``timeframe_minutes`` when needed).
  - Evaluates each strategy independently (simultaneous positions allowed).
  - Combines all strategy trades chronologically against a shared portfolio
    capital pool (via ``PositionSizer``).
  - Reports portfolio-wide metrics + per-strategy breakdown and exports CSV.

Usage:
  python scripts/run_portfolio_backtest.py
  python scripts/run_portfolio_backtest.py --data-file data/nifty_5minute_5yr.csv --start-date 2021-11-29 --tag 5yr
  python scripts/run_portfolio_backtest.py --compounding --initial-capital 200000
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime
from typing import Any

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
from scripts.generate_html_report import generate_report
from src.greeks import DEFAULT_RISK_FREE_RATE, bs_delta, bs_price
from src.indicators import apply_all
from src.position_sizer import PositionSizer
from src.strategies import BaseStrategy, build_portfolio
from src.strike_selector import get_expiry, nearest_strike, select_strike, select_strike_by_delta_fallback
from src.formatting import rs


class _BacktestCandle:
    """Lightweight Candle-like object for SignalEngine evaluation."""

    def __init__(self, row: pd.Series) -> None:
        self.open = float(row["open"])
        self.high = float(row["high"])
        self.low = float(row["low"])
        self.close = float(row["close"])
        self.volume = float(row.get("volume", 0.0))
        ts = row["datetime"]
        if getattr(ts, "tzinfo", None) is None:
            self.timestamp = ts.replace(tzinfo=IST)
        else:
            self.timestamp = ts.astimezone(IST)


def _resample_ohlcv(df: pd.DataFrame, target_minutes: int) -> pd.DataFrame:
    """Resample OHLCV DataFrame to ``target_minutes`` aligned to 09:15 IST."""
    work = df.copy()
    work = work.set_index("datetime").sort_index()
    rule = f"{target_minutes}min"
    agg = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum" if "volume" in work.columns else "first",
    }
    res = work.resample(rule, origin="start_day", offset="15min").agg(agg).dropna(subset=["open", "close"])
    res = res.reset_index()
    res["date"] = res["datetime"].dt.date
    return res


def _select_premium_fallback(
    spot: float, option_type: str, iv: float = 0.14, as_of: date | None = None
) -> tuple[str, float, float]:
    """Select strike closest to 1% of spot using Black-Scholes (~4 DTE), returning (symbol, est_prem, abs_delta)."""
    is_call = option_type.upper() == "CE"
    atm = nearest_strike(spot)
    T = 4.0 / 365.25
    target_prem = spot * 0.01
    best_strike = atm
    best_diff = float("inf")
    best_prem = target_prem
    best_delta = 0.50

    for offset in range(-1500, 1550, 50):
        k = atm + offset
        prem = bs_price(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, is_call)
        diff = abs(prem - target_prem)
        if diff < best_diff:
            best_diff = diff
            best_strike = k
            best_prem = prem
            best_delta = abs(bs_delta(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, is_call))

    expiry = get_expiry(roll_if_today=True, as_of=as_of)
    return f"NIFTY{expiry}{best_strike}{option_type.upper()}", round(max(0.05, best_prem), 2), best_delta


CHARGE_COMPONENTS: list[tuple[str, str]] = [
    ("brokerage", "Brokerage (₹20/order)"),
    ("stt", "STT (0.15% on sell)"),
    ("exchange", "Exchange txn (0.03553%)"),
    ("sebi", "SEBI fee (₹10/crore)"),
    ("stamp", "Stamp duty (0.003% on buy)"),
    ("gst", "GST (18% on brokerage+fees)"),
]


BSE_EXCHANGE_RATE = 0.000325  # BSE (SENSEX) options: 0.0325% of premium turnover, per Kite's contract note


def _charges(sizer: PositionSizer, exchange: Any, buy: float, sell: float) -> dict[str, float]:
    """Round-trip option charges; BSE trades use the BSE exchange rate, everything else the NSE default."""
    if exchange == "BSE":
        return sizer.calculate_options_charges(buy, sell, exchange_rate=BSE_EXCHANGE_RATE)
    return sizer.calculate_options_charges(buy, sell)


def _attach_charge_breakdown(
    sim_df: pd.DataFrame,
    sizer: PositionSizer,
    lot_size: int,
    include_charges: bool,
) -> pd.DataFrame:
    """
    Add per-trade charge components on the 1-lot basis (``chg_<component>``) and,
    when dynamic quantities exist, on the traded-quantity basis (``dyn_chg_<component>``).
    Uses the same entry/exit premiums the P&L simulation used (``entry_prem_used`` /
    ``exit_prem_used``), so components always sum to ``fixed_charges`` / ``dynamic_charges``.
    """
    df = sim_df.copy()
    bases = [("chg_", None)]
    if "dynamic_qty" in df.columns:
        bases.append(("dyn_chg_", "dynamic_qty"))
    for prefix, qty_col in bases:
        rows = []
        for _, r in df.iterrows():
            qty = int(r[qty_col]) if qty_col else int(r.get("lot_units", lot_size))
            if include_charges:
                rows.append(_charges(sizer, r.get("exchange"), float(r["entry_prem_used"]) * qty, float(r["exit_prem_used"]) * qty))
            else:
                rows.append({k: 0.0 for k, _ in CHARGE_COMPONENTS} | {"total": 0.0})
        comp = pd.DataFrame(rows, index=df.index)
        for key, _ in CHARGE_COMPONENTS:
            df[f"{prefix}{key}"] = comp[key].round(2)
        total_col = "dynamic_charges" if qty_col else "fixed_charges"
        if total_col in df.columns:
            drift = abs(float(comp["total"].sum()) - float(df[total_col].sum()))
            if drift > 1.0:
                print(f"WARNING: charge breakdown ({prefix}) differs from {total_col} by {rs(drift, 2)}")
    return df


def _print_charges_summary(
    sim_df: pd.DataFrame,
    include_charges: bool,
    slippage_pts: float,
    slippage_pct: float,
    dynamic: bool = False,
) -> None:
    """Print gross → charges → slippage → net for the primary sizing basis."""
    prefix, gross_col, chg_col, slip_col, net_col, basis = (
        ("dyn_chg_", "dynamic_gross_pnl", "dynamic_charges", "dynamic_slippage", "dynamic_pnl", "traded qty")
        if dynamic and "dyn_chg_brokerage" in sim_df.columns
        else ("chg_", "gross_pnl", "fixed_charges", "fixed_slippage", "pnl", "1 lot/trade")
    )
    n = len(sim_df)
    gross = float(sim_df[gross_col].sum())
    chg = float(sim_df[chg_col].sum())
    slip = float(sim_df[slip_col].sum())
    net = float(sim_df[net_col].sum())
    slip_desc = f"{slippage_pct * 100:.2f}%/side of premium" if slippage_pct > 0 else f"{slippage_pts:g} pt round-trip"
    print(f"\n--- Charges & Costs ({basis}; charges {'ON' if include_charges else 'OFF'}, slippage {slip_desc}) ---")
    print(f"  Gross P&L              : {rs(gross, 2, sign=True)}")
    for key, label in CHARGE_COMPONENTS:
        print(f"  - {label:<28}: {rs(float(sim_df[prefix + key].sum()), 2):>12}")
    print(f"  = Total charges        : {rs(chg, 2)}  ({rs(chg / n if n else 0, 2)}/trade)")
    print(f"  - Slippage             : {rs(slip, 2)}  ({rs(slip / n if n else 0, 2)}/trade)")
    print(f"  Net P&L                : {rs(net, 2, sign=True)}  (costs = {((chg + slip) / gross * 100) if gross > 0 else 0:.1f}% of gross)")


def _simulate_shared_wallet(
    trades_df: pd.DataFrame,
    sizer: PositionSizer,
    initial_capital: float,
    alloc_pct: float,
    max_lots: int,
    base_lots: int,
    compounding: bool,
    slippage_pts: float,
    slippage_pct: float,
    include_charges: bool,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """
    Event-driven single shared wallet across all strategies.

    Trades are replayed in time order (exits before entries at the same
    timestamp). Each entry locks ``premium * qty`` of cash until its exit, so
    concurrent positions from different strategies compete for the same pool.

    Sizing at entry (realized equity = initial capital + closed net P&L):
      - compounding: lots = floor(min(equity * alloc_pct, free_cash) / lot_cost),
        clamped to [1, max_lots]
      - fixed:       lots = the strategy's `lots` (settings.yml), else base_lots
    A trade whose lots cannot be paid from free cash is skipped.

    Returns ``(filled_df, skipped_df, metrics)``; ``filled_df`` carries the same
    ``dynamic_*`` columns as ``PositionSizer.simulate_compounding_backtest``.
    """
    units = sizer.units_per_lot
    df = trades_df.copy().reset_index(drop=True)
    if "lot_units" not in df.columns:  # per-trade contract size (NIFTY default, SENSEX 20)
        df["lot_units"] = units
    df["_entry_ts"] = pd.to_datetime(df["entry_time"])
    df["_exit_ts"] = pd.to_datetime(df["exit_time"])

    events: list[tuple[Any, int, int]] = []  # (timestamp, 0=exit/1=entry, row index)
    for i, r in df.iterrows():
        events.append((r["_entry_ts"], 1, i))
        events.append((r["_exit_ts"], 0, i))
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    cash = float(initial_capital)
    realized_equity = float(initial_capital)
    locked: dict[int, float] = {}
    fills: dict[int, dict[str, Any]] = {}
    skipped: list[int] = []
    max_concurrent = 0

    for _, kind, i in events:
        r = df.loc[i]
        raw = r.get("entry_opt_price")
        entry_prem = float(raw) if pd.notna(raw) and float(raw) > 0 else float(r["entry_spot"]) * 0.01
        u = int(r["lot_units"])
        lot_cost = entry_prem * u

        if kind == 1:  # entry
            affordable = int(cash // lot_cost) if lot_cost > 0 else 0
            if compounding:
                target = int(min(realized_equity * alloc_pct, cash) // lot_cost) if lot_cost > 0 else 0
                lots = min(max_lots, max(1, target))
            else:
                lots = int(r["lots"]) if "lots" in df.columns else base_lots  # per-strategy `lots:` from settings.yml
            if lots > affordable:
                skipped.append(i)
                continue
            cost = round(lot_cost * lots, 2)
            cash -= cost
            locked[i] = cost
            max_concurrent = max(max_concurrent, len(locked))
            fills[i] = {
                "lots": lots,
                "capital_before": round(realized_equity, 2),
                "free_cash_before": round(cash + cost, 2),
                "margin": cost,
                "entry_prem": entry_prem,
            }
        elif i in fills:  # exit of a filled trade
            f = fills[i]
            qty = f["lots"] * u
            opt_pts = float(r.get("opt_points", 0.0))
            exit_prem = max(0.05, entry_prem + opt_pts)
            gross = round(opt_pts * qty, 2)
            chg = round(_charges(sizer, r.get("exchange"), entry_prem * qty, exit_prem * qty)["total"], 2) if include_charges else 0.0
            slip_pts = (entry_prem + exit_prem) * slippage_pct if slippage_pct > 0 else slippage_pts
            slip = round(slip_pts * qty, 2)
            net = round(gross - chg - slip, 2)
            cash += locked.pop(i) + net
            realized_equity = round(realized_equity + net, 2)
            f.update(qty=qty, gross=gross, chg=chg, slip=slip, net=net, equity=realized_equity,
                     exit_prem=exit_prem, slip_pts=slip_pts, concurrent=len(locked))

    filled_idx = sorted(fills, key=lambda k: (df.loc[k, "_exit_ts"], df.loc[k, "_entry_ts"]))
    out = df.loc[filled_idx].copy()

    # Fixed 1-lot reference columns (same basis as FIXED mode)
    f_gross, f_chg, f_slip, f_net = [], [], [], []
    for k in filled_idx:
        f = fills[k]
        u = int(df.loc[k, "lot_units"])
        g = round(float(df.loc[k, "opt_points"]) * u, 2)
        c = round(_charges(sizer, df.loc[k].get("exchange"), f["entry_prem"] * u, f["exit_prem"] * u)["total"], 2) if include_charges else 0.0
        sl = round(f["slip_pts"] * u, 2)
        f_gross.append(g); f_chg.append(c); f_slip.append(sl); f_net.append(round(g - c - sl, 2))
    out["gross_pnl"] = f_gross
    out["fixed_charges"] = f_chg
    out["fixed_slippage"] = f_slip
    out["pnl"] = f_net
    out["fixed_equity"] = (initial_capital + out["pnl"].cumsum()).round(2)
    out["entry_prem_used"] = [round(fills[k]["entry_prem"], 2) for k in filled_idx]
    out["exit_prem_used"] = [round(fills[k]["exit_prem"], 2) for k in filled_idx]
    out["slippage_pts_used"] = [round(fills[k]["slip_pts"], 4) for k in filled_idx]

    out["capital_before"] = [fills[k]["capital_before"] for k in filled_idx]
    out["free_cash_before"] = [fills[k]["free_cash_before"] for k in filled_idx]
    out["dynamic_lots"] = [fills[k]["lots"] for k in filled_idx]
    out["dynamic_qty"] = [fills[k]["qty"] for k in filled_idx]
    out["dynamic_margin"] = [fills[k]["margin"] for k in filled_idx]
    out["dynamic_gross_pnl"] = [fills[k]["gross"] for k in filled_idx]
    out["dynamic_charges"] = [fills[k]["chg"] for k in filled_idx]
    out["dynamic_slippage"] = [fills[k]["slip"] for k in filled_idx]
    out["dynamic_pnl"] = [fills[k]["net"] for k in filled_idx]
    out["dynamic_equity"] = [fills[k]["equity"] for k in filled_idx]
    prev = out["dynamic_lots"].shift(1)
    out["dynamic_action"] = [
        "INITIAL" if pd.isna(p) else ("SCALE_UP" if l > p else ("STEP_DOWN" if l < p else "MAINTAIN"))
        for l, p in zip(out["dynamic_lots"], prev)
    ]
    out["dynamic_peak"] = out["dynamic_equity"].cummax()
    out["dynamic_dd_inr"] = out["dynamic_equity"] - out["dynamic_peak"]
    out["dynamic_dd_pct"] = out["dynamic_dd_inr"] / out["dynamic_peak"] * 100
    out = out.drop(columns=["_entry_ts", "_exit_ts"]).reset_index(drop=True)

    skipped_df = df.loc[skipped].drop(columns=["_entry_ts", "_exit_ts"]).reset_index(drop=True)
    fixed_eq_peak = out["fixed_equity"].cummax()
    metrics = {
        "initial_capital": float(initial_capital),
        "fixed_net_pnl": float(out["pnl"].sum()),
        "final_fixed_equity": float(initial_capital + out["pnl"].sum()),
        "fixed_max_dd_pct": abs(float(((out["fixed_equity"] - fixed_eq_peak) / fixed_eq_peak * 100).min())) if len(out) else 0.0,
        "dynamic_net_pnl": float(out["dynamic_pnl"].sum()),
        "final_dynamic_equity": float(realized_equity),
        "dynamic_max_dd_pct": abs(float(out["dynamic_dd_pct"].min())) if len(out) else 0.0,
        "skipped_trades": len(skipped),
        "max_concurrent_positions": max_concurrent,
        "max_lots_reached": int(out["dynamic_lots"].max()) if len(out) else 0,
        "avg_lots": round(float(out["dynamic_lots"].mean()), 2) if len(out) else 0.0,
    }
    return out, skipped_df, metrics


def _run_strategy_on_df(
    strat: BaseStrategy,
    eval_df: pd.DataFrame,
    lot_size: int,
    leg_filter: str = "BOTH",
) -> list[dict[str, Any]]:
    """Simulate a single strategy over ``eval_df`` and return its trade records."""
    trades: list[dict[str, Any]] = []
    current_trade: dict[str, Any] | None = None
    is_premium_mode = str(getattr(strat.config, "strike_selection_mode", "DELTA")).strip().upper() == "PREMIUM"

    for idx, row in eval_df.iterrows():
        candle = _BacktestCandle(row)
        delta = float(strat.config.target_delta or 0.50)
        approx_delta = min(0.65, max(0.45, delta * 0.85))

        # Check option-level SL / Stepped TSL if strategy supports it
        if current_trade is not None and getattr(strat, "trailing_stop", None) is not None:
            entry_opt = float(current_trade.get("entry_opt_price", 0.0))
            if entry_opt > 0:
                spot_high_chg = float(row["high"]) - current_trade["entry_spot"]
                spot_low_chg = float(row["low"]) - current_trade["entry_spot"]
                if current_trade["option_type"] == "PE":
                    spot_high_chg, spot_low_chg = -spot_low_chg, -spot_high_chg
                opt_high = max(0.5, entry_opt + spot_high_chg * approx_delta)
                opt_low = max(0.5, entry_opt + spot_low_chg * approx_delta)

                # Update peak first, then test low against active SL
                strat.on_option_tick(opt_high)
                sl_hit, sl_reason = strat.on_option_tick(opt_low)
                if sl_hit:
                    sl_price = float(strat.trailing_stop.sl_price or opt_low)
                    opt_pts = round(sl_price - entry_opt, 2)
                    pnl = round(opt_pts * lot_size, 2)
                    current_trade["exit_time"] = row["datetime"]
                    current_trade["exit_spot"] = float(row["close"])
                    current_trade["exit_reason"] = sl_reason
                    current_trade["spot_points"] = round(float(row["close"]) - current_trade["entry_spot"], 2)
                    current_trade["opt_points"] = opt_pts
                    current_trade["pnl"] = pnl
                    current_trade["holding_bars"] = int(idx) - current_trade["entry_bar_idx"]
                    trades.append(current_trade)
                    strat.on_exit_filled()
                    current_trade = None
                    continue

        indicators = {
            "st": float(row["st"]) if pd.notna(row.get("st")) else None,
            "bull_trend": bool(row.get("bull_trend", False)),
            "bear_trend": bool(row.get("bear_trend", False)),
            "ema": float(row["ema"]) if pd.notna(row.get("ema")) else None,
            "rsi": float(row["rsi"]) if pd.notna(row.get("rsi")) else None,
            "cci": float(row["cci"]) if pd.notna(row.get("cci")) else None,
            "upper_bb": float(row["bb_upper"]) if pd.notna(row.get("bb_upper")) else None,
            "lower_bb": float(row["bb_lower"]) if pd.notna(row.get("bb_lower")) else None,
            "r1": float(row["r1"]) if pd.notna(row.get("r1")) else None,
            "s1": float(row["s1"]) if pd.notna(row.get("s1")) else None,
            "williams_r": float(row["williams_r"]) if pd.notna(row.get("williams_r")) else None,
            "cpr_width_pct": float(row["cpr_width_pct"]) if pd.notna(row.get("cpr_width_pct")) else None,
            "cpr_is_narrow": bool(row.get("cpr_is_narrow", False)),
        }

        signal = strat.evaluate(candle, indicators)

        # Exit
        if (signal.exit_ce or signal.exit_pe) and current_trade is not None:
            exit_spot = float(row["close"])
            spot_change = exit_spot - current_trade["entry_spot"]
            if current_trade["option_type"] == "PE":
                spot_change = -spot_change

            opt_pts = round(spot_change * approx_delta, 2)
            pnl = round(opt_pts * lot_size, 2)

            current_trade["exit_time"] = row["datetime"]
            current_trade["exit_spot"] = exit_spot
            current_trade["exit_reason"] = signal.exit_reason
            current_trade["spot_points"] = round(spot_change, 2)
            current_trade["opt_points"] = opt_pts
            current_trade["pnl"] = pnl
            current_trade["holding_bars"] = int(idx) - current_trade["entry_bar_idx"]

            trades.append(current_trade)
            strat.on_exit_filled()
            current_trade = None

        # Entry
        elif signal.ce_entry and current_trade is None and leg_filter in ("BOTH", "CE"):
            symbol, est_opt_price = select_strike_by_delta_fallback(
                float(row["close"]),
                "CE",
                target_delta=float(strat.config.target_delta or 0.65),
                as_of=row["date"],
            )
            current_trade = {
                "strategy_id": strat.strategy_id,
                "strategy_name": strat.name,
                "strategy_label": strat.label,
                "timeframe_minutes": strat.timeframe_minutes,
                "date": row["date"],
                "option_type": "CE",
                "symbol": symbol,
                "entry_time": row["datetime"],
                "entry_spot": float(row["close"]),
                "entry_opt_price": float(est_opt_price),
                "entry_bar_idx": int(idx),
                "rsi": round(float(row["rsi"]), 1) if pd.notna(row.get("rsi")) else None,
                "r1": round(float(row["r1"]), 1) if pd.notna(row.get("r1")) else None,
                "upper_bb": round(float(row["bb_upper"]), 1) if pd.notna(row.get("bb_upper")) else None,
            }
            if getattr(strat, "trailing_stop", None) is not None:
                strat.on_entry_filled("CE", entry_price=float(est_opt_price))
            else:
                strat.on_entry_filled("CE")

        elif signal.pe_entry and current_trade is None and leg_filter in ("BOTH", "PE"):
            if is_premium_mode:
                symbol, est_opt_price, entry_delta = _select_premium_fallback(float(row["close"]), "PE", as_of=row["date"])
            else:
                entry_delta = float(strat.config.target_delta or 0.65)
                symbol, est_opt_price = select_strike_by_delta_fallback(
                    float(row["close"]),
                    "PE",
                    target_delta=entry_delta,
                    as_of=row["date"],
                )
            current_trade = {
                "strategy_id": strat.strategy_id,
                "strategy_name": strat.name,
                "strategy_label": strat.label,
                "timeframe_minutes": strat.timeframe_minutes,
                "date": row["date"],
                "option_type": "PE",
                "symbol": symbol,
                "entry_time": row["datetime"],
                "entry_spot": float(row["close"]),
                "entry_opt_price": float(est_opt_price),
                "entry_delta": float(entry_delta),
                "entry_bar_idx": int(idx),
                "rsi": round(float(row["rsi"]), 1) if pd.notna(row.get("rsi")) else None,
                "s1": round(float(row["s1"]), 1) if pd.notna(row.get("s1")) else None,
                "lower_bb": round(float(row["bb_lower"]), 1) if pd.notna(row.get("bb_lower")) else None,
            }
            if getattr(strat, "trailing_stop", None) is not None:
                strat.on_entry_filled("PE", entry_price=float(est_opt_price))
            else:
                strat.on_entry_filled("PE")

    return trades


def run_portfolio_backtest(
    data_file: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    compounding: bool = False,
    initial_capital: float | None = None,
    alloc_pct: float | None = None,
    max_lots: int | None = None,
    slippage_pts: float = 1.0,
    slippage_pct: float | None = None,
    include_charges: bool = True,
    leg: str = "BOTH",
    strategy_filter: str | None = None,
    tf_data_files: dict[int, str] | None = None,
    tag: str = "2026",
    shared_wallet: bool = False,
    sensex_data_file: str | None = None,
) -> pd.DataFrame:
    """Run portfolio backtest across all enabled strategies in config/settings.yml."""
    cfg = get_settings()
    if slippage_pct is None:
        # Fraction per side; settings.yml stores a percent (0.5 -> 0.005)
        slippage_pct = float(cfg.backtest_slippage_pct) / 100.0
    strategies = build_portfolio(cfg)
    if strategy_filter:
        strategies = [s for s in strategies if s.strategy_id == strategy_filter or s.name == strategy_filter]

    if not strategies:
        print("No enabled strategies found in portfolio configuration.")
        return pd.DataFrame()

    if data_file is None:
        interval_str = f"{cfg.candle_interval_minutes}minute" if cfg.candle_interval_minutes != 3 else "3min"
        data_file = os.path.join(os.path.dirname(__file__), "..", "data", f"nifty_{interval_str}_2026.csv")

    if not os.path.exists(data_file):
        print(f"Data file not found at {data_file}.")
        return pd.DataFrame()

    print(f"Loading base candle data from {data_file}...")
    base_df = pd.read_csv(data_file)
    base_df["datetime"] = pd.to_datetime(base_df["date"])
    base_df["date"] = base_df["datetime"].dt.date

    # Infer base timeframe in minutes from first two rows on same day
    diffs = base_df["datetime"].diff().dt.total_seconds().dropna()
    positive_diffs = diffs[(diffs > 0) & (diffs <= 3600)]
    base_tf = int(round(positive_diffs.median() / 60)) if not positive_diffs.empty else cfg.candle_interval_minutes

    bt_start = start_date or date(2026, 1, 1)
    bt_end = end_date or base_df["date"].max()

    all_trades: list[dict[str, Any]] = []
    tf_cache: dict[int, pd.DataFrame] = {base_tf: base_df}

    # Pre-load any explicit per-timeframe CSV overrides
    if tf_data_files:
        for tf_key, tf_path in tf_data_files.items():
            if not os.path.exists(tf_path):
                raise FileNotFoundError(f"Timeframe data file not found for {tf_key}m: {tf_path}")
            print(f"Loading {tf_key}m candle data from {tf_path}...")
            tf_df = pd.read_csv(tf_path)
            tf_df["datetime"] = pd.to_datetime(tf_df["date"])
            tf_df["date"] = tf_df["datetime"].dt.date
            tf_cache[tf_key] = tf_df

    # NIFTY candles only feed NIFTY strategies; a strategy on another index (SENSEX) is replayed separately below.
    sensex_strats = [s for s in strategies if (s.config.params or {}).get("underlying", "NIFTY").upper() != "NIFTY"]
    nifty_strats = [s for s in strategies if s not in sensex_strats]
    print(f"\nPortfolio: {cfg.portfolio_name} | Enabled Strategies: {len(strategies)}")
    for strat in nifty_strats:
        tf = strat.timeframe_minutes
        if tf not in tf_cache:
            if tf < base_tf:
                raise ValueError(
                    f"Strategy '{strat.strategy_id}' requires {tf}m candles, "
                    f"which is finer than base data ({base_tf}m)."
                )
            print(f"Resampling {base_tf}m data -> {tf}m for {strat.strategy_id}...")
            tf_cache[tf] = _resample_ohlcv(base_df, tf)

        strat_df = tf_cache[tf].copy()
        wr_len = strat.config.params.get("williams_r_length")
        ema_len = strat.config.params.get("ema_length")
        cci_len = strat.config.params.get("cci_length")
        cpr_thresh = float(strat.config.params.get("cpr_narrow_threshold", 0.2))
        strat_df = apply_all(
            strat_df,
            st_atr_period=int(strat.config.params.get("st_atr_period", cfg.st_atr_period)),
            st_factor=float(strat.config.params.get("st_factor", cfg.st_factor)),
            st_buffer_points=float(strat.config.params.get("st_buffer_points", cfg.st_buffer_points)),
            rsi_length=int(strat.config.params.get("rsi_length", cfg.rsi_length)),
            bb_length=int(strat.config.params.get("bb_length", cfg.bb_length)),
            bb_mult=float(strat.config.params.get("bb_mult", cfg.bb_mult)),
            williams_r_length=int(wr_len) if wr_len is not None else None,
            ema_length=int(ema_len) if ema_len is not None else None,
            cci_length=int(cci_len) if cci_len is not None else None,
            cpr_narrow_threshold=cpr_thresh,
        )
        eval_df = strat_df[(strat_df["date"] >= bt_start) & (strat_df["date"] <= bt_end)].copy().reset_index(drop=True)
        strat_trades = _run_strategy_on_df(strat, eval_df, lot_size=cfg.lot_size, leg_filter=leg.upper())
        print(f"  - {strat.label} ({strat.strategy_id}, {tf}m): {len(strat_trades)} trades")
        all_trades.extend(strat_trades)

    sx_trades: list[dict[str, Any]] = []
    if sensex_strats and not shared_wallet:
        print("\n  NOTE: SENSEX strategies skipped (" + ", ".join(x.strategy_id for x in sensex_strats)
              + "): the fixed/compounding paths assume one lot size. Add --shared-wallet to include them.")
    elif sensex_strats:
        from scripts.run_sensex_backtest import SENSEX_LOT, run as run_sensex  # lazy: that script imports this one

        sx_path = sensex_data_file or os.path.join(os.path.dirname(__file__), "..", "data", "sensex_5minute_from2020.csv")
        if not os.path.exists(sx_path):
            raise FileNotFoundError(f"SENSEX data file not found: {sx_path} (see scripts/fetch_historical.py --token 265)")
        sx_df = pd.read_csv(sx_path)
        sx_df["datetime"] = pd.to_datetime(sx_df["date"])
        sx_df["date"] = sx_df["datetime"].dt.date
        for strat in sensex_strats:
            trades = [t for t in run_sensex(strat.config, sx_df, iv=0.14) if bt_start <= t["date"] <= bt_end]
            for t in trades:
                t.update(lot_units=SENSEX_LOT, exchange="BSE")
            print(f"  - {strat.label} ({strat.strategy_id}, {strat.timeframe_minutes}m, SENSEX, BS-priced): {len(trades)} trades")
            sx_trades.extend(trades)
        for t in all_trades:
            t.update(lot_units=cfg.lot_size, exchange="NFO")
        all_trades.extend(sx_trades)

    if not all_trades:
        print("\nNo trades generated across portfolio during this period.")
        return pd.DataFrame()

    trades_df = pd.DataFrame(all_trades)
    trades_df = trades_df.sort_values(by=["exit_time", "entry_time"]).reset_index(drop=True)
    trades_df["lots"] = trades_df["strategy_id"].map({s.strategy_id: s.config.lots for s in strategies}).fillna(1).astype(int)
    if not shared_wallet and (trades_df["lots"] > 1).any():
        # shortcut: per-strategy lots are only replayed by --shared-wallet; add them here if the plain path is needed again
        print("\n  NOTE: per-strategy `lots` > 1 are ignored without --shared-wallet (every trade sized at 1 lot).")

    # Shared Portfolio Capital Pool Simulation
    cap = float(initial_capital if initial_capital is not None else cfg.sizing_initial_capital)
    apct = float(alloc_pct if alloc_pct is not None else cfg.sizing_alloc_pct)
    mlots = int(max_lots if max_lots is not None else cfg.sizing_max_lots)
    use_comp = compounding or (cfg.sizing_mode == "DYNAMIC")

    sizer = PositionSizer(
        initial_capital=cap,
        base_lots=cfg.sizing_base_lots,
        max_lots=mlots,
        profit_step_per_lot=cfg.sizing_profit_step_per_lot,
        min_trades_per_scale=cfg.sizing_min_trades_per_scale,
        step_down_dd_pct=cfg.sizing_step_down_dd_pct,
        units_per_lot=cfg.lot_size,
        alloc_pct=apct,
    )

    skipped_df = pd.DataFrame()
    if shared_wallet:
        sim_df, skipped_df, sz_metrics = _simulate_shared_wallet(
            trades_df,
            sizer,
            initial_capital=cap,
            alloc_pct=apct,
            max_lots=mlots,
            base_lots=cfg.sizing_base_lots,
            compounding=use_comp,
            slippage_pts=slippage_pts,
            slippage_pct=slippage_pct,
            include_charges=include_charges,
        )
    elif use_comp:
        sim_df, sz_metrics = sizer.simulate_compounding_backtest(
            trades_df,
            initial_capital=cap,
            alloc_pct=apct,
            max_lots=mlots,
            slippage_pts=slippage_pts,
            slippage_pct=slippage_pct,
            include_charges=include_charges,
        )
    else:
        sim_df = trades_df.copy()
        gross_list, chg_list, slip_list, net_list = [], [], [], []
        entry_used, exit_used, slip_pts_used = [], [], []
        for _, row in sim_df.iterrows():
            opt_pts = float(row.get("opt_points", 0.0))
            raw_opt = row.get("entry_opt_price")
            entry_prem = (
                float(raw_opt)
                if pd.notna(raw_opt) and float(raw_opt) > 0
                else float(row.get("entry_spot", 24000.0)) * 0.01
            )
            exit_prem = max(0.05, entry_prem + opt_pts)
            f_gross = round(opt_pts * cfg.lot_size, 2)
            f_chg = round(
                sizer.calculate_options_charges(
                    entry_prem * cfg.lot_size,
                    exit_prem * cfg.lot_size,
                )["total"],
                2,
            ) if include_charges else 0.0
            eff_slip_pts = (entry_prem + exit_prem) * slippage_pct if slippage_pct > 0 else slippage_pts
            f_slip = round(eff_slip_pts * cfg.lot_size, 2)
            f_net = round(f_gross - f_chg - f_slip, 2)
            gross_list.append(f_gross)
            chg_list.append(f_chg)
            slip_list.append(f_slip)
            net_list.append(f_net)
            entry_used.append(round(entry_prem, 2))
            exit_used.append(round(exit_prem, 2))
            slip_pts_used.append(round(eff_slip_pts, 4))

        sim_df["entry_prem_used"] = entry_used
        sim_df["exit_prem_used"] = exit_used
        sim_df["slippage_pts_used"] = slip_pts_used
        sim_df["gross_pnl"] = gross_list
        sim_df["fixed_charges"] = chg_list
        sim_df["fixed_slippage"] = slip_list
        sim_df["pnl"] = net_list
        sim_df["fixed_equity"] = (cap + sim_df["pnl"].cumsum()).round(2)
        eq_peak = sim_df["fixed_equity"].cummax()
        dd_pct_series = ((sim_df["fixed_equity"] - eq_peak) / eq_peak * 100.0).fillna(0.0)
        fixed_net_pnl = float(sim_df["pnl"].sum())
        sz_metrics = {
            "initial_capital": cap,
            "fixed_net_pnl": fixed_net_pnl,
            "final_fixed_equity": float(sim_df["fixed_equity"].iloc[-1]),
            "fixed_max_dd_pct": abs(float(dd_pct_series.min())),
        }

    if use_comp and not shared_wallet:
        # simulate_compounding_backtest prices every trade at 1% of spot
        sim_df["entry_prem_used"] = (sim_df["entry_spot"].astype(float) * 0.01).round(2)
        sim_df["exit_prem_used"] = (sim_df["entry_prem_used"] + sim_df["opt_points"].astype(float)).clip(lower=0.05).round(2)
        sim_df["slippage_pts_used"] = (
            (sim_df["entry_prem_used"] + sim_df["exit_prem_used"]) * slippage_pct if slippage_pct > 0 else slippage_pts
        )
    sim_df = _attach_charge_breakdown(sim_df, sizer, cfg.lot_size, include_charges)

    # Summary Output
    print("\n" + "=" * 74)
    print(f"  PORTFOLIO BACKTEST SUMMARY: {cfg.portfolio_name}")
    print(f"  Period: {bt_start} to {bt_end} | Strategies: {sim_df["strategy_id"].nunique()} | Mode: {'DYNAMIC' if use_comp else 'FIXED'}")
    if shared_wallet:
        print(
            f"  Wallet: SINGLE SHARED ("
            + (f"DYNAMIC: alloc {apct:.0%} of equity/trade, max {mlots} lots" if use_comp else "FIXED: per-strategy lots " + str(dict(zip(sim_df["strategy_id"], sim_df["lots"]))))
            + ") | "
            f"Max concurrent positions: {sz_metrics['max_concurrent_positions']} | "
            f"Skipped (insufficient cash): {sz_metrics['skipped_trades']}"
        )
    print("=" * 74)
    total_trades = len(sim_df)
    wins = int((sim_df["pnl"] > 0).sum())
    win_rate = (wins / total_trades) * 100 if total_trades else 0.0
    print(f"Total Portfolio Trades : {total_trades} (Wins: {wins}, Win Rate: {win_rate:.1f}%)")
    print(f"Starting Capital       : {rs(sz_metrics['initial_capital'], 2)}")
    print(f"Fixed 1-Lot Net P&L    : {rs(sz_metrics['fixed_net_pnl'], 2, sign=True)} (Final: {rs(sz_metrics['final_fixed_equity'], 2)})")
    print(f"Max Drawdown (Fixed)   : {sz_metrics.get('fixed_max_dd_pct', 0.0):.2f}%")
    if use_comp or shared_wallet:
        label = "Wallet" if shared_wallet else "Dynamic"
        print(f"{label + ' Net P&L':<23}: {rs(sz_metrics['dynamic_net_pnl'], 2, sign=True)} (Final: {rs(sz_metrics['final_dynamic_equity'], 2)})")
        print(f"{'Max Drawdown (' + label + ')':<23}: {sz_metrics.get('dynamic_max_dd_pct', 0.0):.2f}%")

    _print_charges_summary(sim_df, include_charges, slippage_pts, slippage_pct, dynamic=use_comp)

    print("\n--- Per-Strategy Breakdown (1-Lot Base) ---")
    for sid, grp in sim_df.groupby("strategy_id"):
        s_trades = len(grp)
        s_wins = int((grp["pnl"] > 0).sum())
        s_wr = (s_wins / s_trades) * 100 if s_trades else 0.0
        s_pnl = float(grp["pnl"].sum())
        s_cost = float(grp["fixed_charges"].sum() + grp["fixed_slippage"].sum())
        s_label = str(grp["strategy_label"].iloc[0])
        wallet_str = f" | Wallet P&L: {rs(float(grp['dynamic_pnl'].sum()), 2, sign=True):>14}" if shared_wallet else ""
        print(f"  {sid:<12} | {s_label:<32} | Trades: {s_trades:>4} | WR: {s_wr:>5.1f}% | Net P&L: {rs(s_pnl, 2, sign=True):>13} (costs {rs(s_cost, 0)}){wallet_str}")
    print("=" * 74)

    out_path = os.path.join(os.path.dirname(__file__), "..", "data", f"portfolio_backtest_trades_{tag}.csv")
    sim_df.to_csv(out_path, index=False)
    print(f"\nSaved portfolio trade log to {out_path}")
    if shared_wallet and not skipped_df.empty:
        skip_path = os.path.join(os.path.dirname(__file__), "..", "data", f"portfolio_backtest_skipped_{tag}.csv")
        skipped_df.to_csv(skip_path, index=False)
        print(f"Saved {len(skipped_df)} skipped (insufficient cash) trades to {skip_path}")

    html_path = os.path.join(os.path.dirname(__file__), "..", "data", f"portfolio_backtest_report_{tag}.html")
    generate_report(
        csv_path=out_path,
        html_path=html_path,
        symbol_label=f"{'NIFTY+SENSEX' if sx_trades else 'NIFTY'} ({cfg.portfolio_name})",
        sizing_mode="DYNAMIC" if use_comp else "FIXED",
    )
    print(f"Saved portfolio HTML report to {html_path}")
    return sim_df


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Nifty Strike Engine Portfolio Backtest")
    parser.add_argument("--data-file", type=str, default=None, help="Path to base historical CSV")
    parser.add_argument("--start-date", type=str, default=None, help="Start date YYYY-MM-DD")
    parser.add_argument("--end-date", type=str, default=None, help="End date YYYY-MM-DD")
    parser.add_argument("--compounding", action="store_true", help="Enable compounding lot sizing")
    parser.add_argument("--initial-capital", type=float, default=None, help="Shared starting capital (INR)")
    parser.add_argument("--alloc-pct", type=float, default=None, help="Capital allocation fraction per trade")
    parser.add_argument("--max-lots", type=int, default=None, help="Max lots cap")
    parser.add_argument("--leg", choices=["BOTH", "CE", "PE"], default="BOTH", help="Filter option leg")
    parser.add_argument("--strategy", type=str, default=None, help="Run only a specific strategy ID/name")
    parser.add_argument(
        "--slippage-pct",
        type=float,
        default=None,
        help="Per-side option slippage in percent (default: backtest.slippage_pct in settings.yml; 0 falls back to 1 pt round trip)",
    )
    parser.add_argument("--tf-data", action="append", default=[], help="Override CSV for a timeframe as TF:PATH (e.g. 5:data/nifty_5minute_10yr.csv)")
    parser.add_argument("--tag", type=str, default="2026", help="Output filename tag")
    parser.add_argument(
        "--shared-wallet",
        action="store_true",
        help="Single shared wallet: replay trades in time order, lock premium per open position, "
        "size from free cash (dynamic lots with --compounding or sizing.mode DYNAMIC, else base_lots), skip unaffordable trades",
    )
    parser.add_argument("--sensex-data", type=str, default=None, help="SENSEX 5m CSV for enabled SENSEX strategies (default data/sensex_5minute_from2020.csv); they run only with --shared-wallet")
    args = parser.parse_args()

    s_date = datetime.strptime(args.start_date, "%Y-%m-%d").date() if args.start_date else None
    e_date = datetime.strptime(args.end_date, "%Y-%m-%d").date() if args.end_date else None
    tf_files: dict[int, str] = {}
    for item in args.tf_data:
        tf_str, path_str = item.split(":", 1)
        tf_files[int(tf_str)] = path_str

    run_portfolio_backtest(
        data_file=args.data_file,
        start_date=s_date,
        end_date=e_date,
        compounding=args.compounding,
        initial_capital=args.initial_capital,
        alloc_pct=args.alloc_pct,
        max_lots=args.max_lots,
        slippage_pct=(args.slippage_pct / 100.0) if args.slippage_pct is not None else None,
        leg=args.leg,
        strategy_filter=args.strategy,
        tf_data_files=tf_files or None,
        tag=args.tag,
        shared_wallet=args.shared_wallet,
        sensex_data_file=args.sensex_data,
    )


if __name__ == "__main__":
    main()
