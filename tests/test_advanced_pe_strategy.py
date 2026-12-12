"""
tests/test_advanced_pe_strategy.py
===================================
Tests for Strategy #3 (ADVANCED_PE_V1) and its new indicators:
EMA, CCI, and Traditional Daily CPR (narrow range detection).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import numpy as np
import pandas as pd
import pytest

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

from config.settings import StrategyConfig, _load_yaml_settings
from src.candle_builder import Candle
from src.indicators import apply_all, cci, ema, traditional_pivots
from src.strategies import AdvancedPEStrategy, create_strategy


def _make_strategy(**param_overrides) -> AdvancedPEStrategy:
    params = {
        "warmup_candles": 300,
        "st_atr_period": 10,
        "st_factor": 2.0,
        "ema_length": 200,
        "rsi_length": 20,
        "rsi_entry_threshold": 30.0,
        "rsi_exit_threshold": 45.0,
        "cci_length": 20,
        "cci_threshold": -200.0,
        "williams_r_length": 14,
        "williams_r_threshold": -85.0,
        "cpr_narrow_threshold": 0.2,
        "bb_length": 20,
        "bb_mult": 2.0,
    }
    params.update(param_overrides)
    cfg = StrategyConfig(
        id="strategy_3",
        name="ADVANCED_PE_V1",
        label="Strategy #3 — Advanced PE-Only",
        enabled=True,
        timeframe_minutes=5,
        max_trades_per_day=1,
        strike_selection_mode="DELTA",
        target_delta=0.65,
        entry_cutoff_time="14:45",
        eod_exit_time="15:20",
        skip_first_candle=True,
        params=params,
    )
    return AdvancedPEStrategy(config=cfg)


def _base_indicators(**overrides) -> dict:
    ind = {
        "st": 24100.0,
        "bull_trend": False,
        "bear_trend": True,
        "ema": 24200.0,
        "rsi": 25.0,
        "cci": -220.0,
        "williams_r": -90.0,
        "s1": 24050.0,
        "r1": 24350.0,
        "cpr_width_pct": 0.12,
        "cpr_is_narrow": True,
        "lower_bb": 24020.0,
        "upper_bb": 24300.0,
    }
    ind.update(overrides)
    return ind


def _candle(hh: int, mm: int, close: float = 24000.0, day: date = date(2026, 6, 15)) -> Candle:
    return Candle(
        timestamp=datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST),
        open=close + 10.0,
        high=close + 15.0,
        low=close - 5.0,
        close=close,
        volume=1000,
    )


def test_ema_and_cci_indicators() -> None:
    n = 220
    closes = np.linspace(24000.0, 23500.0, n)
    df = pd.DataFrame({
        "open": closes + 5.0,
        "high": closes + 10.0,
        "low": closes - 10.0,
        "close": closes,
        "volume": np.ones(n) * 1000,
        "date": [date(2026, 6, 15)] * n,
    })
    df = ema(df, length=200)
    df = cci(df, length=20)

    assert pd.isna(df["ema"].iloc[100])
    assert pd.notna(df["ema"].iloc[-1])
    # In a steady downtrend, close < EMA(200) and CCI < 0
    assert df["close"].iloc[-1] < df["ema"].iloc[-1]
    assert df["cci"].iloc[-1] < 0


def test_traditional_pivots_cpr_narrow_and_wide_from_dict() -> None:
    df = pd.DataFrame({"open": [24000.0], "high": [24010.0], "low": [23990.0], "close": [24005.0]})
    # Narrow CPR: P=24000, prev_high=24020, prev_low=23980 => BC=24000, TC=24000 => width=0.0%
    narrow_pivots = {
        "pivot": 24000.0,
        "r1": 24020.0,
        "s1": 23980.0,
        "prev_high": 24020.0,
        "prev_low": 23980.0,
    }
    res_narrow = traditional_pivots(df.copy(), daily_pivots=narrow_pivots, cpr_narrow_threshold=0.2)
    assert bool(res_narrow["cpr_is_narrow"].iloc[0]) is True
    assert res_narrow["cpr_width_pct"].iloc[0] == pytest.approx(0.0)

    # Wide CPR: P=24000, prev_high=24200, prev_low=23900 => BC=24050, TC=23950 => |TC-BC|=100 => 0.4167% > 0.2%
    wide_pivots = {
        "pivot": 24000.0,
        "r1": 24100.0,
        "s1": 23800.0,
        "prev_high": 24200.0,
        "prev_low": 23900.0,
    }
    res_wide = traditional_pivots(df.copy(), daily_pivots=wide_pivots, cpr_narrow_threshold=0.2)
    assert bool(res_wide["cpr_is_narrow"].iloc[0]) is False
    assert res_wide["cpr_width_pct"].iloc[0] == pytest.approx((100.0 / 24000.0) * 100.0)


def test_traditional_pivots_cpr_from_dataframe_dates() -> None:
    d1 = date(2026, 6, 12)
    d2 = date(2026, 6, 15)
    df = pd.DataFrame({
        "date": [d1, d1, d2, d2],
        "open": [24000.0, 24000.0, 24000.0, 23990.0],
        "high": [24010.0, 24010.0, 24005.0, 23995.0],
        "low": [23990.0, 23990.0, 23985.0, 23980.0],
        "close": [24000.0, 24000.0, 23990.0, 23985.0],
    })
    res = traditional_pivots(df, cpr_narrow_threshold=0.2)
    # Day 2 uses Day 1 (H=24010, L=23990, C=24000 -> P=24000, BC=24000, TC=24000 -> narrow=True)
    assert bool(res["cpr_is_narrow"].iloc[-1]) is True
    assert res["s1"].iloc[-1] == pytest.approx(23990.0)


def test_strategy_3_registry_and_yaml_config() -> None:
    data = _load_yaml_settings("config/settings.yml")
    s3_cfg = next(s for s in data["portfolio_strategies"] if s["id"] == "strategy_3")
    assert s3_cfg["name"] == "ADVANCED_PE_V1"
    assert isinstance(s3_cfg["enabled"], bool)  # toggled by the user in settings.yml
    assert s3_cfg["timeframe_minutes"] == 5
    assert s3_cfg["eod_exit_time"] == "15:20"
    assert s3_cfg["params"]["warmup_candles"] == 300

    strat = create_strategy(StrategyConfig(**s3_cfg))
    assert isinstance(strat, AdvancedPEStrategy)


def test_strategy_3_pe_entry_all_conditions_and_single_condition_blocks() -> None:
    strat = _make_strategy()
    c = _candle(10, 0, close=24000.0)

    # All 8 conditions satisfied -> PE entry fires
    res = strat.evaluate(c, _base_indicators())
    assert res.pe_entry is True
    assert res.ce_entry is False

    # Each single failing condition must block PE entry
    failing_cases = [
        {"bear_trend": False, "bull_trend": True},
        {"st": 23990.0},                  # close >= st
        {"ema": 23990.0},                 # close >= ema
        {"rsi": 30.0},                    # rsi not < 30
        {"cci": -200.0},                  # cci not < -200
        {"williams_r": -85.0},            # williams_r not < -85
        {"s1": 23995.0},                  # close >= s1
        {"cpr_is_narrow": False},         # CPR not narrow
        {"lower_bb": 23995.0},            # close >= lower_bb
    ]
    for overrides in failing_cases:
        blocked = strat.evaluate(c, _base_indicators(**overrides))
        assert blocked.pe_entry is False, f"Expected PE entry blocked for {overrides}"
        assert blocked.ce_entry is False


def test_strategy_3_exits_only_on_rsi_above_45_or_eod_1520() -> None:
    strat = _make_strategy()
    strat.on_entry_filled("PE")

    # Supertrend flip alone must NOT exit Strategy #3
    res_flip = strat.evaluate(
        _candle(11, 0, close=24150.0),
        _base_indicators(bull_trend=True, bear_trend=False, rsi=44.9),
    )
    assert res_flip.exit_pe is False

    # RSI > 45 triggers exit
    res_rsi = strat.evaluate(
        _candle(11, 3, close=24160.0),
        _base_indicators(rsi=45.1),
    )
    assert res_rsi.exit_pe is True
    assert "45" in res_rsi.exit_reason

    # Hard EOD 15:20 triggers exit even if RSI <= 45
    strat2 = _make_strategy()
    strat2.on_entry_filled("PE")
    res_eod = strat2.evaluate(
        _candle(15, 20, close=24010.0),
        _base_indicators(rsi=35.0),
    )
    assert res_eod.exit_pe is True
    assert "15:20" in res_eod.exit_reason
