"""
scripts/run_sensex_backtest.py
==============================
Offline backtest of Strategy #7 (SENSEX_CE_V1) on SENSEX 5-minute index candles.

Kite serves index candles only, so option prices are Black-Scholes estimates at a
constant IV: the strike (100-pt step) whose price is nearest ``params.target_premium``
is chosen at entry, and the same strike is re-priced at exit with the remaining time.
Weekly expiry is the Thursday on/after the entry day (Friday before 2025-09-01);
exchange holidays are not shifted. Treat results as approximate.

P&L is 1 lot, net of BSE option charges (exchange 0.0325%, confirmed with Kite's
virtual contract note) and ``backtest.slippage_pct`` per side.

Usage:
  venv/bin/python scripts/run_sensex_backtest.py --tag s7_sensex
  venv/bin/python scripts/run_sensex_backtest.py --cpr-wide 0.5 --tag s7_cpr05
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, time, timedelta
from typing import Any

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import StrategyConfig, get_settings
from scripts.generate_html_report import generate_report
from scripts.run_portfolio_backtest import (
    IST,
    _attach_charge_breakdown,
    _BacktestCandle,
    _print_charges_summary,
)
from src.formatting import rs
from src.greeks import DEFAULT_RISK_FREE_RATE, bs_delta, bs_price
from src.indicators import apply_all
from src.position_sizer import PositionSizer
from src.strategies import create_strategy

SENSEX_LOT = 20  # BFO lot size per Kite instrument master (Dec 2026)
STRIKE_STEP = 100
BSE_EXCHANGE_RATE = 0.000325  # 0.0325% of premium turnover
THURSDAY_EXPIRY_FROM = date(2025, 9, 1)
MARKET_CLOSE = time(15, 30)


class _BseSizer:
    """Charge calculator with BSE exchange rate, duck-typed for ``_attach_charge_breakdown``."""

    @staticmethod
    def calculate_options_charges(buy_value: float, sell_value: float) -> dict[str, float]:
        return PositionSizer.calculate_options_charges(buy_value, sell_value, exchange_rate=BSE_EXCHANGE_RATE)


def _expiry(d: date) -> date:
    wd = 3 if d >= THURSDAY_EXPIRY_FROM else 4  # shortcut: holidays not shifted
    return d + timedelta(days=(wd - d.weekday()) % 7)


def _years_left(ts: datetime, expiry: date) -> float:
    end = datetime.combine(expiry, MARKET_CLOSE, tzinfo=IST)
    return max((end - ts.astimezone(IST)).total_seconds(), 60.0) / (365.25 * 86400)


def _pick_strike(spot: float, t: float, iv: float, target: float) -> tuple[int, float]:
    atm = round(spot / STRIKE_STEP) * STRIKE_STEP
    cands = range(atm - 120 * STRIKE_STEP, atm + 121 * STRIKE_STEP, STRIKE_STEP)
    k = min(cands, key=lambda k: abs(bs_price(spot, k, t, DEFAULT_RISK_FREE_RATE, iv, True) - target))
    return k, bs_price(spot, k, t, DEFAULT_RISK_FREE_RATE, iv, True)


def _pick_strike_by_delta(spot: float, t: float, iv: float, target_delta: float) -> tuple[int, float]:
    atm = round(spot / STRIKE_STEP) * STRIKE_STEP
    cands = range(atm - 120 * STRIKE_STEP, atm + 121 * STRIKE_STEP, STRIKE_STEP)
    k = min(cands, key=lambda k: abs(bs_delta(spot, k, t, DEFAULT_RISK_FREE_RATE, iv, True) - target_delta))
    return k, bs_price(spot, k, t, DEFAULT_RISK_FREE_RATE, iv, True)


def run(cfg_s: StrategyConfig, df: pd.DataFrame, iv: float, target_delta: float | None = None,
        use_premium: bool = False) -> list[dict[str, Any]]:
    """
    Strike rule: ``target_delta`` if given, else the strategy's own ``strike_selection_mode``
    (DELTA with ``target_delta``, or PREMIUM with ``params.target_premium``). ``use_premium`` forces PREMIUM.
    """
    if target_delta is None and not use_premium and cfg_s.strike_selection_mode == "DELTA":
        target_delta = float(cfg_s.target_delta)
    strat = create_strategy(cfg_s)
    p = cfg_s.params
    df = apply_all(
        df,
        st_atr_period=int(p["st_atr_period"]),
        st_factor=float(p["st_factor"]),
        rsi_length=int(p["rsi_length"]),
        bb_length=int(p["bb_length"]),
        bb_mult=float(p["bb_mult"]),
        williams_r_length=int(p["williams_r_length"]) if p.get("williams_r_length") is not None else None,
    ).reset_index(drop=True)
    target = float(p.get("target_premium", 500.0))
    trades: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    for idx, row in df.iterrows():
        ts = row["datetime"]
        tsl = getattr(strat, "trailing_stop", None)
        if cur is not None and tsl is not None:
            # Re-price the held strike at the candle open/high/low. Order assumed open, high, then low
            # (optimistic for the trailing step); a gap through the stop fills at the open price.
            t = _years_left(ts, cur["expiry"])
            px = lambda spot: max(0.05, bs_price(spot, cur["strike"], t, DEFAULT_RISK_FREE_RATE, iv, True))  # noqa: E731
            sl_before = tsl.sl_price or 0.0
            open_px = px(float(row["open"]))
            hit, reason = (True, "Stop Loss") if open_px <= sl_before else (False, "")
            fill = open_px
            if not hit:
                tsl.update_and_check(px(float(row["high"])))
                hit, reason = tsl.update_and_check(px(float(row["low"])))
                fill = float(tsl.sl_price or 0.0)
            if hit:
                cur.update(
                    exit_time=ts, exit_spot=float(row["close"]), exit_reason=reason,
                    opt_points=round(fill - cur["entry_opt_price"], 2),
                    spot_points=round(float(row["close"]) - cur["entry_spot"], 2),
                    holding_bars=int(idx) - cur["entry_bar_idx"],
                )
                trades.append(cur)
                strat.on_exit_filled()
                cur = None
                continue
        candle = _BacktestCandle(row)
        nn = lambda c: float(row[c]) if pd.notna(row.get(c)) else None  # noqa: E731
        ind = {
            "bull_trend": bool(row.get("bull_trend", False)),
            "bear_trend": bool(row.get("bear_trend", False)),
            "rsi": nn("rsi"), "upper_bb": nn("bb_upper"), "lower_bb": nn("bb_lower"),
            "r1": nn("r1"), "s1": nn("s1"), "cpr_width_pct": nn("cpr_width_pct"),
            "williams_r": nn("williams_r"),
        }
        sig = strat.evaluate(candle, ind)
        if cur is not None and sig.exit_ce:
            exit_prem = max(0.05, bs_price(
                float(row["close"]), cur["strike"], _years_left(ts, cur["expiry"]),
                DEFAULT_RISK_FREE_RATE, iv, True))
            cur.update(
                exit_time=ts, exit_spot=float(row["close"]), exit_reason=sig.exit_reason,
                opt_points=round(exit_prem - cur["entry_opt_price"], 2),
                spot_points=round(float(row["close"]) - cur["entry_spot"], 2),
                holding_bars=int(idx) - cur["entry_bar_idx"],
            )
            trades.append(cur)
            strat.on_exit_filled()
            cur = None
        elif cur is None and sig.ce_entry:
            exp = _expiry(row["date"])
            t_left = _years_left(ts, exp)
            if target_delta is not None:
                k, prem = _pick_strike_by_delta(float(row["close"]), t_left, iv, target_delta)
            else:
                k, prem = _pick_strike(float(row["close"]), t_left, iv, target)
            cur = {
                "strategy_id": strat.strategy_id, "strategy_name": strat.name, "strategy_label": strat.label,
                "timeframe_minutes": strat.timeframe_minutes, "date": row["date"], "option_type": "CE",
                "symbol": f"SENSEX{exp:%d%b%y}{k}CE".upper(), "strike": k, "expiry": exp,
                "entry_bar_idx": int(idx), "entry_time": ts, "entry_spot": float(row["close"]), "entry_opt_price": round(prem, 2),
                "rsi": round(ind["rsi"], 1), "r1": round(ind["r1"], 1),
                "upper_bb": round(ind["upper_bb"], 1), "cpr_width_pct": round(ind["cpr_width_pct"], 3),
            }
            strat.on_entry_filled("CE", entry_price=round(prem, 2))
    return trades


def main() -> None:
    ap = argparse.ArgumentParser(description="Sensex CE strategy backtest (strategy_7 / strategy_8)")
    ap.add_argument("--strategy", default="strategy_7", help="Sensex strategy id from settings.yml (default strategy_7)")
    ap.add_argument("--data-file", default="data/sensex_5minute_from2020.csv")
    ap.add_argument("--start-date", default="2020-01-01")
    ap.add_argument("--end-date", default=None)
    ap.add_argument("--iv", type=float, default=0.14, help="Constant IV for option pricing (default 0.14)")
    ap.add_argument("--delta", type=float, default=None, help="Override: pick the strike by |delta| (default: the strategy's strike_selection_mode)")
    ap.add_argument("--premium", type=float, default=None, help="Override: pick the strike nearest this premium (e.g. 500)")
    ap.add_argument("--cpr-wide", type=float, default=None, help="Override params.cpr_wide_threshold")
    ap.add_argument("--sl-pct", type=float, default=None, help="Override option stop-loss fraction (0 = no stop)")
    ap.add_argument("--no-tsl", action="store_true", help="Fixed stop only: no trailing steps")
    ap.add_argument("--tsl", default=None, help="Override trailing steps as TRIGGER,MOVE fractions, e.g. 0.15,0.10")
    ap.add_argument("--slippage-pct", type=float, default=None, help="Per-side %% of premium (default: settings)")
    ap.add_argument("--initial-capital", type=float, default=None)
    ap.add_argument("--tag", default="s7_sensex")
    a = ap.parse_args()

    cfg = get_settings()
    cfg_s = next(s for s in cfg.portfolio_strategies if s.id == a.strategy)
    if a.premium is not None:
        cfg_s.params["target_premium"] = a.premium
    if a.cpr_wide is not None:
        cfg_s.params["cpr_wide_threshold"] = a.cpr_wide
    if a.sl_pct is not None:
        cfg_s.params.pop("initial_sl_pct", None)
        if a.sl_pct > 0:
            cfg_s.params["initial_sl_pct"] = a.sl_pct
    if a.no_tsl:
        cfg_s.params["tsl_trigger_pct"] = cfg_s.params["tsl_move_pct"] = 0.0
    if a.tsl:
        cfg_s.params["tsl_trigger_pct"], cfg_s.params["tsl_move_pct"] = (float(x) for x in a.tsl.split(","))
    slip = (a.slippage_pct if a.slippage_pct is not None else cfg.backtest_slippage_pct) / 100.0
    cap = float(a.initial_capital or cfg.sizing_initial_capital)

    df = pd.read_csv(a.data_file)
    df["datetime"] = pd.to_datetime(df["date"])
    df["date"] = df["datetime"].dt.date
    start = date.fromisoformat(a.start_date)
    end = date.fromisoformat(a.end_date) if a.end_date else df["date"].max()
    # Indicators warm up on the full history; trades only from ``start``.
    trades = [t for t in run(cfg_s, df, a.iv, a.delta, use_premium=a.premium is not None) if start <= t["date"] <= end]
    if not trades:
        print("No trades generated.")
        return

    sim = pd.DataFrame(trades).sort_values("exit_time").reset_index(drop=True)
    sim["entry_prem_used"] = sim["entry_opt_price"]
    sim["exit_prem_used"] = (sim["entry_opt_price"] + sim["opt_points"]).clip(lower=0.05).round(2)
    sim["slippage_pts_used"] = (sim["entry_prem_used"] + sim["exit_prem_used"]) * slip
    sim["gross_pnl"] = (sim["opt_points"] * SENSEX_LOT).round(2)
    sim["fixed_slippage"] = (sim["slippage_pts_used"] * SENSEX_LOT).round(2)
    sim["fixed_charges"] = [
        _BseSizer.calculate_options_charges(e * SENSEX_LOT, x * SENSEX_LOT)["total"]
        for e, x in zip(sim["entry_prem_used"], sim["exit_prem_used"])
    ]
    sim["pnl"] = (sim["gross_pnl"] - sim["fixed_charges"] - sim["fixed_slippage"]).round(2)
    sim["fixed_equity"] = (cap + sim["pnl"].cumsum()).round(2)
    sim = _attach_charge_breakdown(sim, _BseSizer(), SENSEX_LOT, True)  # type: ignore[arg-type]

    dd = abs(float(((sim["fixed_equity"] - sim["fixed_equity"].cummax()) / sim["fixed_equity"].cummax()).min())) * 100
    wins = int((sim["pnl"] > 0).sum())
    print("=" * 74)
    print(f"  {cfg_s.label} ({cfg_s.id}) SENSEX BACKTEST | {start} to {end} | IV {a.iv:.0%} | strike: {f"premium ~{a.premium}" if a.premium is not None else f"delta {a.delta if a.delta is not None else cfg_s.target_delta}" if (a.delta is not None or cfg_s.strike_selection_mode == "DELTA") else "premium ~" + str(cfg_s.params["target_premium"])} | CPR wide filter: {cfg_s.params.get('cpr_wide_threshold', 'off')}")
    print("=" * 74)
    print(f"Trades: {len(sim)} (Wins: {wins}, Win Rate: {wins / len(sim) * 100:.1f}%) | 1 lot = {SENSEX_LOT} units")
    print(f"Avg entry premium : {rs(float(sim['entry_prem_used'].mean()), 2)}")
    print(f"Net P&L (1 lot)   : {rs(float(sim['pnl'].sum()), 2, sign=True)} | Max DD {dd:.2f}% | Worst {rs(float(sim['pnl'].min()), 0, sign=True)}")
    _print_charges_summary(sim, True, 0.0, slip)
    print("  (Exchange txn line above is labelled with the NSE rate; this run used the BSE rate, 0.0325%.)")
    print("\n--- By year ---")
    sim["year"] = pd.to_datetime(sim["date"]).dt.year
    for y, g in sim.groupby("year"):
        print(f"  {y}: {len(g):>3} trades | WR {(g['pnl'] > 0).mean() * 100:>5.1f}% | Net {rs(float(g['pnl'].sum()), 0, sign=True):>12}")
    print("\n--- By exit reason ---")
    for r, g in sim.groupby("exit_reason"):
        print(f"  {r:<22}: {len(g):>3} trades | Net {rs(float(g['pnl'].sum()), 0, sign=True):>12}")

    base = os.path.join(os.path.dirname(__file__), "..", "data")
    out = os.path.join(base, f"portfolio_backtest_trades_{a.tag}.csv")
    sim.drop(columns=["year", "expiry"]).to_csv(out, index=False)
    html = os.path.join(base, f"portfolio_backtest_report_{a.tag}.html")
    generate_report(csv_path=out, html_path=html, symbol_label=f"SENSEX ({cfg_s.label})",
                    lot_size_override=SENSEX_LOT, sizing_mode="FIXED")
    print(f"\nSaved {out}\nSaved {html}")


if __name__ == "__main__":
    main()
