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
    slippage_pct: float = 0.0,
    include_charges: bool = True,
    leg: str = "BOTH",
    strategy_filter: str | None = None,
    tf_data_files: dict[int, str] | None = None,
    tag: str = "2026",
) -> pd.DataFrame:
    """Run portfolio backtest across all enabled strategies in config/settings.yml."""
    cfg = get_settings()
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

    print(f"\nPortfolio: {cfg.portfolio_name} | Enabled Strategies: {len(strategies)}")
    for strat in strategies:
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

    if not all_trades:
        print("\nNo trades generated across portfolio during this period.")
        return pd.DataFrame()

    trades_df = pd.DataFrame(all_trades)
    trades_df = trades_df.sort_values(by=["exit_time", "entry_time"]).reset_index(drop=True)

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

    if use_comp:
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
        for _, row in sim_df.iterrows():
            opt_pts = float(row.get("opt_points", 0.0))
            raw_opt = row.get("entry_opt_price")
            entry_prem = (
                float(raw_opt)
                if pd.notna(raw_opt) and float(raw_opt) > 0
                else float(row.get("entry_spot", 24000.0)) * 0.008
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

    # Summary Output
    print("\n" + "=" * 74)
    print(f"  PORTFOLIO BACKTEST SUMMARY: {cfg.portfolio_name}")
    print(f"  Period: {bt_start} to {bt_end} | Strategies: {len(strategies)} | Mode: {'DYNAMIC' if use_comp else 'FIXED'}")
    print("=" * 74)
    total_trades = len(sim_df)
    wins = int((sim_df["pnl"] > 0).sum())
    win_rate = (wins / total_trades) * 100 if total_trades else 0.0
    print(f"Total Portfolio Trades : {total_trades} (Wins: {wins}, Win Rate: {win_rate:.1f}%)")
    print(f"Starting Capital       : ₹{sz_metrics['initial_capital']:,.2f}")
    print(f"Fixed 1-Lot Net P&L    : ₹{sz_metrics['fixed_net_pnl']:+,.2f} (Final: ₹{sz_metrics['final_fixed_equity']:,.2f})")
    print(f"Max Drawdown (Fixed)   : {sz_metrics.get('fixed_max_dd_pct', 0.0):.2f}%")
    if use_comp:
        print(f"Dynamic Net P&L        : ₹{sz_metrics['dynamic_net_pnl']:+,.2f} (Final: ₹{sz_metrics['final_dynamic_equity']:,.2f})")
        print(f"Max Drawdown (Dynamic) : {sz_metrics.get('dynamic_max_dd_pct', 0.0):.2f}%")

    print("\n--- Per-Strategy Breakdown (1-Lot Base) ---")
    for sid, grp in sim_df.groupby("strategy_id"):
        s_trades = len(grp)
        s_wins = int((grp["pnl"] > 0).sum())
        s_wr = (s_wins / s_trades) * 100 if s_trades else 0.0
        s_pnl = float(grp["pnl"].sum())
        s_label = str(grp["strategy_label"].iloc[0])
        print(f"  {sid:<12} | {s_label:<32} | Trades: {s_trades:>4} | WR: {s_wr:>5.1f}% | P&L: ₹{s_pnl:>+10,.2f}")
    print("=" * 74)

    out_path = os.path.join(os.path.dirname(__file__), "..", "data", f"portfolio_backtest_trades_{tag}.csv")
    sim_df.to_csv(out_path, index=False)
    print(f"\nSaved portfolio trade log to {out_path}")

    html_path = os.path.join(os.path.dirname(__file__), "..", "data", f"portfolio_backtest_report_{tag}.html")
    generate_report(
        csv_path=out_path,
        html_path=html_path,
        symbol_label=f"NIFTY ({cfg.portfolio_name})",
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
    parser.add_argument("--slippage-pct", type=float, default=0.0, help="Per-side option slippage in percent (e.g. 0.5 for 0.5%%)")
    parser.add_argument("--tf-data", action="append", default=[], help="Override CSV for a timeframe as TF:PATH (e.g. 5:data/nifty_5minute_10yr.csv)")
    parser.add_argument("--tag", type=str, default="2026", help="Output filename tag")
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
        slippage_pct=args.slippage_pct / 100.0,
        leg=args.leg,
        strategy_filter=args.strategy,
        tf_data_files=tf_files or None,
        tag=args.tag,
    )


if __name__ == "__main__":
    main()
