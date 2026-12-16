"""
tests/test_overbought_zone_strategy.py
======================================
Unit tests for Strategy #6 (OVERBOUGHT_ZONE_CE_V1).
"""

from __future__ import annotations

import zoneinfo
from datetime import datetime, timezone

import pandas as pd

from config.settings import StrategyConfig, _load_yaml_settings
from src.candle_builder import Candle
from src.strategies import OverboughtZoneCEStrategy, create_strategy

IST = zoneinfo.ZoneInfo("Asia/Kolkata")

BULL = {"bull_trend": True, "bear_trend": False, "rsi": 80.0, "cci": 300.0,
        "williams_r": -10.0, "r1": 100.0, "s1": 50.0, "upper_bb": 100.0, "lower_bb": 50.0}


def _candle(hour: int, minute: int, close: float = 110.0) -> Candle:
    dt = datetime(2026, 3, 10, hour, minute, tzinfo=IST)
    return Candle(timestamp=dt.astimezone(timezone.utc), open=close, high=close,
                  low=close, close=close, volume=1000)


def _strategy() -> OverboughtZoneCEStrategy:
    cfg = next(StrategyConfig(**s) for s in _load_yaml_settings()["portfolio_strategies"]
               if s["id"] == "strategy_6")
    strat = create_strategy(cfg)
    assert isinstance(strat, OverboughtZoneCEStrategy)
    return strat


def test_config() -> None:
    s = _strategy()
    p = s.config.params
    assert s.timeframe_minutes == 3 and s.config.name == "OVERBOUGHT_ZONE_CE_V1"
    assert (s.config.entry_cutoff_time, s.config.eod_exit_time) == ("14:45", "15:20")
    assert (p["st_atr_period"], p["st_factor"]) == (10, 2.0)
    assert (p["rsi_length"], p["rsi_overbought"]) == (14, 78.0)
    assert (p["cci_length"], p["cci_threshold"]) == (20, 280.0)
    assert (p["williams_r_length"], p["williams_r_threshold"]) == (14, -15.0)
    assert (p["bb_length"], p["bb_mult"]) == (20, 3.0)
    assert s.signal_engine.rsi_overbought == 78.0
    assert p["initial_sl_pct"] == 0.15


def test_enters_on_first_candle_when_all_conditions_hold() -> None:
    r = _strategy().evaluate(_candle(9, 15), BULL)
    assert r.ce_entry and not r.pe_entry


def test_each_entry_condition_is_required() -> None:
    bad = [("bull_trend", False), ("rsi", 78.0), ("cci", 280.0), ("williams_r", -15.0),
           ("cci", None), ("williams_r", None), ("r1", 120.0), ("upper_bb", 120.0)]
    for key, val in bad:
        assert not _strategy().evaluate(_candle(10, 0), {**BULL, key: val}).ce_entry, (key, val)


def test_exits_on_supertrend_flip_and_eod_1520() -> None:
    s = _strategy()
    s.on_entry_filled("CE")
    r = s.evaluate(_candle(10, 3), {**BULL, "bull_trend": False, "bear_trend": True})
    assert r.exit_ce and r.exit_reason == "ST Flip Exit"

    s = _strategy()
    s.on_entry_filled("CE")
    r = s.evaluate(_candle(15, 20), BULL)
    assert r.exit_ce and r.exit_reason == "EOD 15:20 Exit"


def test_compute_indicators_adds_cci_and_williams_r() -> None:
    n = 300
    close = pd.Series(range(n), dtype=float) + 100.0
    df = pd.DataFrame({
        "datetime": pd.date_range("2026-03-02 09:15", periods=n, freq="3min", tz=IST),
        "open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 0,
    })
    df["date"] = df["datetime"].dt.date
    _, ind = _strategy().compute_indicators(df, daily_pivots={"r1": 1.0, "s1": 0.0})
    assert ind["cci"] is not None and ind["williams_r"] is not None
    assert -100.0 <= ind["williams_r"] <= 0.0


def test_fixed_15pct_stop_loss_without_trailing() -> None:
    s = _strategy()
    s.on_entry_filled("CE", entry_price=100.0)
    assert s.on_option_tick(86.0) == (False, "")      # -14%: still open
    hit, reason = s.on_option_tick(85.0)              # -15%: stopped
    assert hit and "15" in reason
