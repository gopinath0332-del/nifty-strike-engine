"""
tests/test_sensex_ce_strategy.py
================================
Unit tests for Strategy #7 (SENSEX_CE_V1) and its offline backtest helpers.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import zoneinfo

from config.settings import StrategyConfig, _load_yaml_settings
from src.candle_builder import Candle
from src.strategies import MomentumBreakoutCEStrategy, create_strategy
from scripts.run_sensex_backtest import _BseSizer, _expiry, _pick_strike

IST = zoneinfo.ZoneInfo("Asia/Kolkata")
BULL = {"bull_trend": True, "bear_trend": False, "rsi": 75.0, "r1": 100.0, "s1": 50.0,
        "upper_bb": 100.0, "lower_bb": 50.0, "cpr_width_pct": 0.2}


def _candle(hour: int, minute: int, close: float = 110.0) -> Candle:
    dt = datetime(2026, 3, 10, hour, minute, tzinfo=IST)
    return Candle(timestamp=dt.astimezone(timezone.utc), open=close, high=close, low=close, close=close, volume=1)


def _strategy() -> MomentumBreakoutCEStrategy:
    cfg = next(StrategyConfig(**s) for s in _load_yaml_settings()["portfolio_strategies"] if s["id"] == "strategy_7")
    s = create_strategy(cfg)
    assert isinstance(s, MomentumBreakoutCEStrategy)
    return s


def test_config() -> None:
    s = _strategy()
    p = s.config.params
    assert (s.timeframe_minutes, s.config.eod_exit_time) == (5, "15:20")
    assert (s.config.strike_selection_mode, s.config.target_delta) == ("DELTA", 0.50)
    assert (p["st_factor"], p["rsi_length"], p["bb_length"], p["bb_mult"]) == (1.5, 14, 20, 2.5)
    assert p["underlying"] == "SENSEX" and "target_premium" not in p  # delta mode; premium rule is documented, not active
    assert p["initial_sl_pct"] == 0.17 and not p.get("tsl_trigger_pct")  # fixed stop, no trailing
    assert "cpr_wide_threshold" not in p  # filter dropped: it reduced backtest P&L
    assert s.config.enabled and s.config.params["lot_size"] == 20 and s.config.params["roll_if_expiry_day"] is False


def test_entry_from_0915() -> None:
    assert _strategy().evaluate(_candle(9, 15), BULL).ce_entry
    assert _strategy().evaluate(_candle(10, 0), {**BULL, "cpr_width_pct": 5.0}).ce_entry  # no CPR filter


def test_optional_cpr_filter_when_configured() -> None:
    s = _strategy()
    s.config.params["cpr_wide_threshold"] = 0.35
    assert s.evaluate(_candle(10, 0), {**BULL, "cpr_width_pct": 0.349}).ce_entry
    assert not s.evaluate(_candle(10, 0), {**BULL, "cpr_width_pct": 0.35}).ce_entry  # wide
    assert not s.evaluate(_candle(10, 0), {**BULL, "cpr_width_pct": None}).ce_entry  # unknown


def test_exit_on_supertrend_flip_and_never_pe() -> None:
    s = _strategy()
    s.on_entry_filled("CE")
    bear = {**BULL, "bull_trend": False, "bear_trend": True}
    r = s.evaluate(_candle(11, 0), bear)
    assert r.exit_ce and not r.pe_entry


def test_expiry_weekday_changes_on_2025_09_01() -> None:
    assert _expiry(date(2026, 12, 15)).weekday() == 3  # Thursday
    assert _expiry(date(2025, 3, 3)).weekday() == 4    # Friday before the change


def test_pick_strike_lands_near_target_premium() -> None:
    k, prem = _pick_strike(80000.0, 4 / 365.25, 0.14, 500.0)
    assert k % 100 == 0 and abs(prem - 500.0) < 30


def test_bse_charges_match_kite_contract_note() -> None:
    # Kite virtual contract note, 20 qty @ 500: exchange 3.25 per side, STT 15 on sell.
    c = _BseSizer.calculate_options_charges(10000.0, 10000.0)
    assert c["exchange"] == 6.5 and c["stt"] == 15.0


def test_shared_wallet_uses_per_trade_lot_units_and_bse_charges() -> None:
    import pandas as pd
    from scripts.run_portfolio_backtest import _simulate_shared_wallet
    from src.position_sizer import PositionSizer

    t0 = pd.Timestamp("2026-03-10 10:00", tz=IST)
    row = {"entry_time": t0, "exit_time": t0 + pd.Timedelta(minutes=30), "entry_spot": 80000.0,
           "entry_opt_price": 500.0, "opt_points": 100.0}
    df = pd.DataFrame([{**row, "lot_units": 20, "exchange": "BSE"}, {**row, "lot_units": 65, "exchange": "NFO"}])
    out, skipped, _ = _simulate_shared_wallet(
        df, PositionSizer(units_per_lot=65), initial_capital=1e6, alloc_pct=0.35, max_lots=10,
        base_lots=1, compounding=False, slippage_pts=0.0, slippage_pct=0.0, include_charges=True)
    assert skipped.empty
    bse, nfo = out[out["exchange"] == "BSE"].iloc[0], out[out["exchange"] == "NFO"].iloc[0]
    assert (bse["dynamic_qty"], nfo["dynamic_qty"]) == (20, 65)
    assert bse["gross_pnl"] == 2000.0 and nfo["gross_pnl"] == 6500.0
    assert bse["fixed_charges"] == round(
        PositionSizer.calculate_options_charges(10000.0, 12000.0, exchange_rate=0.000325)["total"], 2)


def test_portfolio_backtest_runs_sensex_strategy_only_from_the_sensex_path(tmp_path, monkeypatch) -> None:
    """strategy_7 is enabled, so the portfolio backtest must not also replay it on NIFTY candles."""
    import os
    import pandas as pd
    import scripts.run_portfolio_backtest as rpb
    import scripts.run_sensex_backtest as rsb

    def candles(minutes: int) -> str:
        idx = pd.date_range("2026-03-10 09:15", periods=60, freq=f"{minutes}min", tz="Asia/Kolkata")
        df = pd.DataFrame({"date": idx.astype(str), "open": 24000.0, "high": 24001.0, "low": 23999.0,
                           "close": 24000.0, "volume": 1})
        path = tmp_path / f"n{minutes}.csv"
        df.to_csv(path, index=False)
        return str(path)

    t0 = pd.Timestamp("2026-03-10 10:00", tz="Asia/Kolkata")
    fake = [{"strategy_id": "strategy_7", "strategy_name": "SENSEX_CE_V1", "strategy_label": "S7", "timeframe_minutes": 5,
             "date": t0.date(), "option_type": "CE", "symbol": "SENSEXTEST", "entry_time": t0,
             "exit_time": t0 + pd.Timedelta(minutes=30), "entry_spot": 80000.0, "exit_spot": 80100.0,
             "entry_opt_price": 500.0, "opt_points": 50.0, "exit_reason": "ST Flip Exit", "rsi": 72.0, "r1": 80000.0, "upper_bb": 80050.0, "spot_points": 100.0, "holding_bars": 6}]
    # One fake trade per enabled SENSEX strategy (strategy_7 and strategy_8), tagged with that strategy's id.
    monkeypatch.setattr(rsb, "run", lambda cfg_s, *a, **k: [{**fake[0], "strategy_id": cfg_s.id}])
    sx = tmp_path / "sx.csv"
    pd.DataFrame({"date": ["2026-03-10 09:15:00+05:30"], "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
                  "volume": [0]}).to_csv(sx, index=False)

    kwargs = dict(data_file=candles(5), tf_data_files={3: candles(3)}, start_date=t0.date(), end_date=t0.date(),
                  tag="pytest_s7", sensex_data_file=str(sx))
    try:
        out = rpb.run_portfolio_backtest(shared_wallet=True, **kwargs)
        s7 = out[out["strategy_id"] == "strategy_7"]
        assert len(s7) == 1 and s7.iloc[0]["symbol"] == "SENSEXTEST" and s7.iloc[0]["dynamic_qty"] == 20
        fixed = rpb.run_portfolio_backtest(shared_wallet=False, **kwargs)  # fixed path: Sensex skipped, not mispriced
        assert fixed.empty or "strategy_7" not in set(fixed["strategy_id"])
    finally:
        for f in ("portfolio_backtest_trades_pytest_s7.csv", "portfolio_backtest_report_pytest_s7.html"):
            p = os.path.join(os.path.dirname(rpb.__file__), "..", "data", f)
            if os.path.exists(p):
                os.remove(p)


def test_backtest_follows_the_configured_strike_rule() -> None:
    """Default = the config's DELTA 0.50; --premium style override gives the nearer-Rs500 strike."""
    import pandas as pd
    from scripts.run_sensex_backtest import _pick_strike, _pick_strike_by_delta
    k_delta, p_delta = _pick_strike_by_delta(80000.0, 4 / 365.25, 0.14, 0.50)
    k_prem, p_prem = _pick_strike(80000.0, 4 / 365.25, 0.14, 500.0)
    assert abs(k_delta - 80000) <= 300 and abs(p_prem - 500) < 30 and p_delta > 0 and k_prem % 100 == 0
