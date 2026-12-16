"""
tests/test_gap_up_call_strategy.py
==================================
Unit tests for Strategy #5 (GAP_UP_CALL_V1).
"""

from __future__ import annotations

from datetime import datetime, timezone
import zoneinfo

from config.settings import _load_yaml_settings, StrategyConfig
from src.candle_builder import Candle
from src.strategies import MomentumBreakoutCEStrategy, create_strategy

IST = zoneinfo.ZoneInfo("Asia/Kolkata")

BULL = {"bull_trend": True, "bear_trend": False, "rsi": 70.0,
        "r1": 100.0, "s1": 50.0, "upper_bb": 100.0, "lower_bb": 50.0}


def _candle(hour: int, minute: int, open_: float, close: float) -> Candle:
    dt = datetime(2026, 3, 10, hour, minute, tzinfo=IST)
    return Candle(timestamp=dt.astimezone(timezone.utc), open=open_, high=max(open_, close),
                  low=min(open_, close), close=close, volume=1000)


def _strategy(sid: str = "strategy_5") -> MomentumBreakoutCEStrategy:
    cfg = next(StrategyConfig(**s) for s in _load_yaml_settings()["portfolio_strategies"]
               if s["id"] == sid)
    strat = create_strategy(cfg)
    assert isinstance(strat, MomentumBreakoutCEStrategy)
    return strat


def test_strategy_5_config() -> None:
    s = _strategy()
    p = s.config.params
    assert s.config.enabled and s.timeframe_minutes == 5
    assert (s.config.entry_cutoff_time, s.config.eod_exit_time) == ("14:45", "15:20")
    assert (p["st_atr_period"], p["st_factor"]) == (10, 1.8)
    assert (p["rsi_length"], p["rsi_overbought"]) == (20, 68.0)
    assert (p["bb_length"], p["bb_mult"]) == (20, 3.3)
    assert s.signal_engine.rsi_overbought == 68.0


def test_enters_on_first_candle_when_green() -> None:
    assert _strategy().evaluate(_candle(9, 15, 105.0, 110.0), BULL).ce_entry


def test_red_or_doji_candle_blocks_entry() -> None:
    assert not _strategy().evaluate(_candle(10, 0, 115.0, 110.0), BULL).ce_entry
    assert not _strategy().evaluate(_candle(10, 0, 110.0, 110.0), BULL).ce_entry


def test_each_entry_condition_is_required() -> None:
    for key, bad in [("bull_trend", False), ("rsi", 68.0), ("r1", 120.0), ("upper_bb", 120.0)]:
        assert not _strategy().evaluate(_candle(10, 0, 105.0, 110.0), {**BULL, key: bad}).ce_entry, key


def test_strategy_4_ignores_candle_colour() -> None:
    assert _strategy("strategy_4").evaluate(_candle(10, 0, 115.0, 110.0), {**BULL, "rsi": 75.0}).ce_entry


def test_exits_on_supertrend_flip_and_eod_1520() -> None:
    s = _strategy()
    s.on_entry_filled("CE")
    r = s.evaluate(_candle(10, 5, 110.0, 110.0), {**BULL, "bull_trend": False, "bear_trend": True})
    assert r.exit_ce and r.exit_reason == "ST Flip Exit"

    s = _strategy()
    s.on_entry_filled("CE")
    r = s.evaluate(_candle(15, 20, 110.0, 110.0), BULL)
    assert r.exit_ce and r.exit_reason == "EOD 15:20 Exit"


def test_fixed_13pct_stop_loss_without_trailing() -> None:
    s = _strategy()
    s.on_entry_filled("CE", entry_price=100.0)
    assert s.on_option_tick(88.0) == (False, "")      # -12%: still open
    hit, reason = s.on_option_tick(87.0)              # -13%: stop loss
    assert hit and reason == "Stop Loss (-13%)"

    s = _strategy()
    s.on_entry_filled("CE", entry_price=100.0)
    s.on_option_tick(150.0)                           # +50%: stop does not trail
    assert s.trailing_stop.sl_price == 87.0
    assert s.on_option_tick(88.0) == (False, "")


def test_strategy_4_has_no_option_stop() -> None:
    s = _strategy("strategy_4")
    s.on_entry_filled("CE", entry_price=100.0)
    assert s.trailing_stop is None and s.on_option_tick(1.0) == (False, "")
