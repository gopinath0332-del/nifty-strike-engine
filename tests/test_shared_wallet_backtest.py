"""
tests/test_shared_wallet_backtest.py
====================================
Tests for the single shared-wallet simulation in scripts/run_portfolio_backtest.py.
"""

from __future__ import annotations

import pandas as pd

from scripts.run_portfolio_backtest import _simulate_shared_wallet
from src.position_sizer import PositionSizer

UNITS = 65


def _trade(sid: str, entry: str, exit_: str, prem: float, opt_pts: float) -> dict:
    return {
        "strategy_id": sid,
        "strategy_label": sid,
        "date": entry[:10],
        "entry_time": f"{entry}+05:30",
        "exit_time": f"{exit_}+05:30",
        "entry_spot": 25000.0,
        "entry_opt_price": prem,
        "opt_points": opt_pts,
    }


def _sim(trades: list[dict], capital: float, compounding: bool = True, alloc: float = 1.0):
    sizer = PositionSizer(initial_capital=capital, units_per_lot=UNITS, alloc_pct=alloc)
    return _simulate_shared_wallet(
        pd.DataFrame(trades).sort_values("exit_time"),
        sizer,
        initial_capital=capital,
        alloc_pct=alloc,
        max_lots=10,
        base_lots=1,
        compounding=compounding,
        slippage_pts=0.0,
        slippage_pct=0.0,
        include_charges=False,
    )


def test_overlapping_trade_skipped_when_cash_locked() -> None:
    # 1 lot costs 200 * 65 = 13,000. Capital 20,000 affords only one open lot.
    trades = [
        _trade("s1", "2026-01-05 09:30:00", "2026-01-05 15:20:00", 200.0, 10.0),
        _trade("s2", "2026-01-05 10:00:00", "2026-01-05 11:00:00", 200.0, 10.0),
    ]
    filled, skipped, m = _sim(trades, capital=20000.0)
    assert list(filled["strategy_id"]) == ["s1"]
    assert list(skipped["strategy_id"]) == ["s2"]
    assert m["max_concurrent_positions"] == 1
    assert m["final_dynamic_equity"] == 20000.0 + 10.0 * UNITS


def test_cash_released_on_exit_before_entry_at_same_timestamp() -> None:
    trades = [
        _trade("s1", "2026-01-05 09:30:00", "2026-01-05 10:00:00", 200.0, 0.0),
        _trade("s2", "2026-01-05 10:00:00", "2026-01-05 11:00:00", 200.0, 0.0),
    ]
    filled, skipped, _ = _sim(trades, capital=20000.0)
    assert len(filled) == 2 and skipped.empty


def test_concurrent_positions_split_free_cash() -> None:
    # Capital 100k, alloc 100%: first trade takes 7 lots (91k), second gets what's left (0 lots -> skipped)
    # With alloc 50%: first 3 lots (39k), second min(50k, 61k)=50k -> 3 lots.
    trades = [
        _trade("s1", "2026-01-05 09:30:00", "2026-01-05 15:20:00", 200.0, 0.0),
        _trade("s2", "2026-01-05 10:00:00", "2026-01-05 11:00:00", 200.0, 0.0),
    ]
    filled, skipped, _ = _sim(trades, capital=100000.0, alloc=1.0)
    assert list(filled["dynamic_lots"]) == [7] and len(skipped) == 1
    filled, skipped, m = _sim(trades, capital=100000.0, alloc=0.5)
    assert sorted(filled["dynamic_lots"]) == [3, 3] and skipped.empty
    assert m["max_concurrent_positions"] == 2


def test_fixed_mode_uses_base_lots() -> None:
    trades = [_trade("s1", "2026-01-05 09:30:00", "2026-01-05 15:20:00", 200.0, 5.0)]
    filled, _, m = _sim(trades, capital=100000.0, compounding=False)
    assert list(filled["dynamic_lots"]) == [1]
    assert m["dynamic_net_pnl"] == 5.0 * UNITS


def test_fixed_mode_uses_per_strategy_lots() -> None:
    trades = [
        {**_trade("s1", "2026-01-05 09:30:00", "2026-01-05 11:00:00", 100.0, 10.0), "lots": 2},
        {**_trade("s2", "2026-01-06 09:30:00", "2026-01-06 11:00:00", 100.0, 10.0), "lots": 1},
    ]
    filled, skipped, _ = _sim(trades, capital=100000.0, compounding=False)
    assert list(filled["dynamic_lots"]) == [2, 1]
    assert skipped.empty
