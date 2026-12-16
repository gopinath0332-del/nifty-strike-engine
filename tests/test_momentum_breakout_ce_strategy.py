"""
tests/test_momentum_breakout_ce_strategy.py
=============================================
Unit tests for Strategy #4 (MOMENTUM_BREAKOUT_CE_V1).
"""

from __future__ import annotations

from datetime import datetime, timezone
import zoneinfo

from config.settings import _load_yaml_settings, StrategyConfig
from src.candle_builder import Candle
from src.strategies import MomentumBreakoutCEStrategy, create_strategy

IST = zoneinfo.ZoneInfo("Asia/Kolkata")

BULL = {"bull_trend": True, "bear_trend": False, "rsi": 75.0,
        "r1": 100.0, "s1": 50.0, "upper_bb": 100.0, "lower_bb": 50.0}
BEAR = {"bull_trend": False, "bear_trend": True, "rsi": 20.0,
        "r1": 200.0, "s1": 150.0, "upper_bb": 200.0, "lower_bb": 150.0}


def _candle(hour: int, minute: int, close: float) -> Candle:
    dt = datetime(2026, 3, 10, hour, minute, tzinfo=IST)
    return Candle(timestamp=dt.astimezone(timezone.utc), open=close, high=close,
                  low=close, close=close, volume=1000)


def _strategy() -> MomentumBreakoutCEStrategy:
    cfg = next(StrategyConfig(**s) for s in _load_yaml_settings()["portfolio_strategies"]
               if s["id"] == "strategy_4")
    strat = create_strategy(cfg)
    assert isinstance(strat, MomentumBreakoutCEStrategy)
    return strat


def test_strategy_4_config() -> None:
    s = _strategy()
    assert s.timeframe_minutes == 3
    assert s.config.eod_exit_time == "15:10"
    assert s.config.params["entry_start_time"] == "09:30"
    assert s.config.params["st_factor"] == 2.3
    assert (s.config.params["bb_length"], s.config.params["bb_mult"]) == (15, 3.0)


def test_entry_waits_for_candle_opening_at_0930() -> None:
    s = _strategy()
    assert not s.evaluate(_candle(9, 27, 110.0), BULL).ce_entry   # 09:27-09:30 candle
    assert s.evaluate(_candle(9, 30, 110.0), BULL).ce_entry       # 09:30-09:33 candle


def test_each_entry_condition_is_required() -> None:
    for key, bad in [("bull_trend", False), ("rsi", 70.0), ("r1", 120.0), ("upper_bb", 120.0)]:
        assert not _strategy().evaluate(_candle(10, 0, 110.0), {**BULL, key: bad}).ce_entry, key


def test_never_enters_pe() -> None:
    r = _strategy().evaluate(_candle(10, 0, 100.0), BEAR)
    assert not r.pe_entry and not r.ce_entry


def test_exits_on_supertrend_flip_and_eod_1510() -> None:
    s = _strategy()
    s.on_entry_filled("CE")
    assert not s.evaluate(_candle(10, 0, 110.0), BULL).exit_ce
    r = s.evaluate(_candle(10, 3, 110.0), {**BULL, "bull_trend": False, "bear_trend": True})
    assert r.exit_ce and r.exit_reason == "ST Flip Exit"

    s = _strategy()
    s.on_entry_filled("CE")
    r = s.evaluate(_candle(15, 10, 110.0), BULL)
    assert r.exit_ce and r.exit_reason == "EOD 15:10 Exit"
