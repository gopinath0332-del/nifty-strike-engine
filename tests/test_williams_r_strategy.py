"""
tests/test_williams_r_strategy.py
================================
Unit tests for Williams %R indicator, SteppedTrailingStop,
and Strategy #2 (WILLIAMS_R_CE_V1).
"""

from __future__ import annotations

import threading

from datetime import datetime, timezone
import zoneinfo

import numpy as np
import pandas as pd
import pytest

from config.settings import StrategyConfig, _load_yaml_settings
from src.candle_builder import Candle
from src.indicators import apply_all, williams_r
from src.strategies import SteppedTrailingStop, WilliamsRCEStrategy, create_strategy

IST = zoneinfo.ZoneInfo("Asia/Kolkata")


def _make_candle(hour: int, minute: int, close: float, day: int = 10) -> Candle:
    dt = datetime(2026, 3, day, hour, minute, tzinfo=IST)
    return Candle(
        timestamp=dt.astimezone(timezone.utc),
        open=close - 5,
        high=close + 5,
        low=close - 10,
        close=close,
        volume=1000,
    )


def _make_strategy(**param_overrides) -> WilliamsRCEStrategy:
    cfg = StrategyConfig(
        id="strategy_2",
        name="WILLIAMS_R_CE_V1",
        enabled=True,
        timeframe_minutes=3,
        max_trades_per_day=1,
        strike_selection_mode="DELTA",
        target_delta=0.65,
        entry_cutoff_time="14:45",
        eod_exit_time="15:10",
        skip_first_candle=True,
        params={
            "bb_length": 15,
            "bb_mult": 3.0,
            "williams_r_length": 14,
            "williams_r_threshold": -30.0,
            "initial_sl_pct": 0.13,
            "tsl_trigger_pct": 0.15,
            "tsl_move_pct": 0.10,
            **param_overrides,
        },
    )
    return WilliamsRCEStrategy(config=cfg)


def test_williams_r_formula_and_bounds() -> None:
    df = pd.DataFrame({
        "open": [100 + i for i in range(20)],
        "high": [105 + i for i in range(20)],
        "low": [95 + i for i in range(20)],
        "close": [104 + i for i in range(20)],
        "volume": [1000] * 20,
    })
    out = williams_r(df.copy(), length=14)
    valid = out["williams_r"].dropna()
    assert len(valid) == 7
    assert (valid <= 0.0).all()
    assert (valid >= -100.0).all()

    # Last bar: HH(14) = 105+19 = 124, LL(14) = 95+6 = 101, Close = 123
    expected = ((124.0 - 123.0) / (124.0 - 101.0)) * -100.0
    assert out["williams_r"].iloc[-1] == pytest.approx(expected, rel=1e-6)


def test_stepped_trailing_stop_initial_and_ratchet() -> None:
    tsl = SteppedTrailingStop(initial_sl_pct=0.13, step_trigger_pct=0.15, step_move_pct=0.10)
    tsl.reset(100.0)
    assert tsl.sl_price == pytest.approx(87.0)

    # Not hit above 87
    hit, _ = tsl.update_and_check(90.0)
    assert not hit

    # +15% -> SL moves +10% (87 -> 97)
    hit, _ = tsl.update_and_check(115.0)
    assert not hit
    assert tsl.current_step == 1
    assert tsl.sl_price == pytest.approx(97.0)

    # +30% -> SL moves +10% (97 -> 107)
    hit, _ = tsl.update_and_check(130.0)
    assert not hit
    assert tsl.current_step == 2
    assert tsl.sl_price == pytest.approx(107.0)

    # +45% -> SL moves +10% (107 -> 117)
    hit, _ = tsl.update_and_check(145.0)
    assert not hit
    assert tsl.current_step == 3
    assert tsl.sl_price == pytest.approx(117.0)

    # Dip to 120 does not move SL backward or trigger
    hit, _ = tsl.update_and_check(120.0)
    assert not hit
    assert tsl.sl_price == pytest.approx(117.0)

    # Breach 117 triggers Trailing SL
    hit, reason = tsl.update_and_check(117.0)
    assert hit
    assert "Trailing SL" in reason


def test_stepped_trailing_stop_initial_sl_trigger() -> None:
    tsl = SteppedTrailingStop(initial_sl_pct=0.13, step_trigger_pct=0.15, step_move_pct=0.10)
    tsl.reset(200.0)
    hit, reason = tsl.update_and_check(174.0)
    assert hit
    assert "Stop Loss (-13%)" == reason


def test_williams_r_ce_entry_and_pe_suppression() -> None:
    strat = _make_strategy()
    base_ind = {
        "bull_trend": True,
        "bear_trend": False,
        "rsi": 74.0,
        "upper_bb": 24100.0,
        "lower_bb": 23900.0,
        "r1": 24050.0,
        "s1": 23850.0,
        "williams_r": -35.0,  # Below -30 -> should block CE
    }

    # Blocked when Williams %R <= -30
    res_blocked = strat.evaluate(_make_candle(10, 0, 24150.0), base_ind)
    assert not res_blocked.ce_entry
    assert not res_blocked.pe_entry

    # Fires when Williams %R > -30
    good_ind = {**base_ind, "williams_r": -20.0}
    res_ok = strat.evaluate(_make_candle(10, 3, 24150.0), good_ind)
    assert res_ok.ce_entry
    assert not res_ok.pe_entry

    # PE conditions never trigger PE entry
    strat2 = _make_strategy()
    bear_ind = {
        "bull_trend": False,
        "bear_trend": True,
        "rsi": 22.0,
        "upper_bb": 24100.0,
        "lower_bb": 23900.0,
        "r1": 24050.0,
        "s1": 23850.0,
        "williams_r": -90.0,
    }
    res_pe = strat2.evaluate(_make_candle(10, 6, 23800.0), bear_ind)
    assert not res_pe.pe_entry
    assert not res_pe.ce_entry


def test_williams_r_ce_eod_exit_at_1510() -> None:
    strat = _make_strategy()
    strat.on_entry_filled("CE", entry_price=150.0)
    ind = {
        "bull_trend": True,
        "bear_trend": False,
        "rsi": 65.0,
        "upper_bb": 24100.0,
        "lower_bb": 23900.0,
        "r1": 24050.0,
        "s1": 23850.0,
        "williams_r": -20.0,
    }
    res = strat.evaluate(_make_candle(15, 10, 24120.0), ind)
    assert res.exit_ce
    assert res.exit_reason == "EOD 15:10 Exit"


def test_strategy_2_registry_and_settings_yaml() -> None:
    data = _load_yaml_settings("config/settings.yml")
    strategies = data.get("portfolio_strategies", [])
    s2 = [s for s in strategies if s.get("id") == "strategy_2"]
    assert len(s2) == 1
    assert s2[0]["name"] == "WILLIAMS_R_CE_V1"
    assert s2[0]["enabled"] is True
    assert s2[0]["timeframe_minutes"] == 3
    assert s2[0]["params"]["st_factor"] == 3.0
    assert s2[0]["target_delta"] == 0.65
    assert s2[0]["eod_exit_time"] == "15:10"

    cfg = StrategyConfig(**s2[0])
    strat = create_strategy(cfg)
    assert isinstance(strat, WilliamsRCEStrategy)


def test_rsi_thresholds_from_settings_and_params() -> None:
    """Global indicators.rsi thresholds reach the engine; params override them."""
    from types import SimpleNamespace

    from src.strategies import BaseV9Strategy

    settings = SimpleNamespace(rsi_overbought=68.0, rsi_oversold=32.0)
    base_cfg = dict(id="strategy_x", name="X", entry_cutoff_time="14:45", eod_exit_time="15:10")

    s1 = BaseV9Strategy(config=StrategyConfig(**base_cfg), settings=settings)  # type: ignore[arg-type]
    assert (s1.signal_engine.rsi_overbought, s1.signal_engine.rsi_oversold) == (68.0, 32.0)

    s2 = WilliamsRCEStrategy(
        config=StrategyConfig(**base_cfg, params={"rsi_overbought": 65, "rsi_oversold": 35}),
        settings=settings,  # type: ignore[arg-type]
    )
    assert (s2.signal_engine.rsi_overbought, s2.signal_engine.rsi_oversold) == (65.0, 35.0)


def test_production_rsi_thresholds_reach_portfolio() -> None:
    """Every enabled V9-engine strategy uses the thresholds from settings.yml."""
    from types import SimpleNamespace

    data = _load_yaml_settings("config/settings.yml")
    settings = SimpleNamespace(rsi_overbought=data["rsi_overbought"], rsi_oversold=data["rsi_oversold"])
    for raw in data["portfolio_strategies"]:
        cfg = StrategyConfig(**raw)
        if cfg.id not in ("strategy_1", "strategy_2"):
            continue
        eng = create_strategy(cfg, settings=settings).signal_engine  # type: ignore[arg-type]
        exp_ob = float(cfg.params.get("rsi_overbought", data["rsi_overbought"]))
        exp_os = float(cfg.params.get("rsi_oversold", data["rsi_oversold"]))
        assert (eng.rsi_overbought, eng.rsi_oversold) == (exp_ob, exp_os)


def test_live_session_subscribes_open_option_token() -> None:
    """The option's ticks must reach on_option_tick, or the SL/TSL never fires live."""
    from unittest.mock import MagicMock

    from src.session_manager import SessionManager, _StrategySlot

    s = _make_strategy()
    s.on_entry_filled("CE")  # live path: OrderManager fills, SessionManager arms the stop
    om = MagicMock(open_symbol="NIFTY16DEC2625900CE", entry_price=200.0)
    om._strike_selector.get_instrument.return_value = {"instrument_token": 12345}
    sm = SessionManager.__new__(SessionManager)
    sm._slots = [_StrategySlot(strategy=s, order_manager=om, state_manager=None, timeframe_minutes=3)]
    sm._option_tokens, sm._ticker, sm._subscribed, sm._sub_lock = {}, None, set(), threading.Lock()

    sm._sync_option_subscriptions()

    assert sm._option_tokens == {12345: sm._slots}
    assert s.on_option_tick(174.0) == (True, "Stop Loss (-13%)")


def test_new_position_token_subscribed_even_if_another_thread_syncs_first() -> None:
    """Strategy 1 exits (and syncs) between Strategy 7's buy and its own sync: the new token must still be subscribed."""
    from unittest.mock import MagicMock

    from src.session_manager import SessionManager, _StrategySlot

    s = _make_strategy()
    s.on_entry_filled("CE")
    om = MagicMock(open_symbol="NIFTY16DEC2625900CE", entry_price=200.0)
    om._strike_selector.get_instrument.return_value = {"instrument_token": 12345}
    sm = SessionManager.__new__(SessionManager)
    sm._slots = [_StrategySlot(strategy=s, order_manager=om, state_manager=None, timeframe_minutes=3)]
    sm._option_tokens, sm._ticker, sm._subscribed, sm._sub_lock = {}, MagicMock(), set(), threading.Lock()

    sm._sync_option_subscriptions()  # the other strategy's exit thread
    sm._sync_option_subscriptions()  # the entry's own sync

    sm._ticker.subscribe.assert_called_once_with([12345])
    assert sm._subscribed == {12345}


def test_reconnect_exhausted_keeps_watchdog_running() -> None:
    """The watchdog does the EOD exits over REST; stopping it would leave positions open overnight."""
    from unittest.mock import MagicMock

    from src.session_manager import SessionManager

    sm = SessionManager.__new__(SessionManager)
    sm._notifier, sm._running = MagicMock(), True

    sm._on_noreconnect(None)

    assert sm._running is True and sm._ws_dead is True
    sm._notifier.error.assert_called_once()


def test_failed_stop_exit_keeps_strategy_and_stop_armed():
    """If the stop-loss sell fails, the strategy must not think it is flat."""
    from unittest.mock import MagicMock

    from src.session_manager import SessionManager, _StrategySlot

    s = _make_strategy()
    s.on_entry_filled("CE", entry_price=200.0)
    om = MagicMock(open_symbol="NIFTY16DEC2625900CE")
    om.handle_exit.return_value = False
    sm = SessionManager.__new__(SessionManager)
    sm._spot = 25900.0
    slot = _StrategySlot(strategy=s, order_manager=om, state_manager=None, timeframe_minutes=3)

    sm._handle_option_sl_exit(slot, "Stop Loss (-13%)", 170.0, _make_candle(10, 0, 25900.0).timestamp)

    assert s.position == "CE" and s.trailing_stop.is_active


def test_trailing_stop_step_survives_restart(tmp_path) -> None:
    """Entry ₹200, high ₹280 puts the stop at ₹214. After a restart it must stay there, not fall back to ₹174."""
    from unittest.mock import MagicMock

    from src.session_manager import SessionManager, _StrategySlot
    from src.state_manager import StateManager

    sym = "NIFTY16DEC2625900CE"
    state = StateManager(state_file=str(tmp_path / "active_position_strategy_2.json"))
    state.record_entry(trade_id="T1", symbol=sym, option_type="CE", entry_price=200.0,
                       entry_time=datetime.now(tz=zoneinfo.ZoneInfo("Asia/Kolkata")), qty=65, spot_price=25900.0)

    def session(strategy):
        om = MagicMock(open_symbol=sym, entry_price=200.0)
        om._strike_selector.get_instrument.return_value = {"instrument_token": 12345}
        sm = SessionManager.__new__(SessionManager)
        sm._slots = [_StrategySlot(strategy=strategy, order_manager=om, state_manager=state, timeframe_minutes=3)]
        sm._option_tokens, sm._ticker, sm._subscribed, sm._sub_lock = {}, None, set(), threading.Lock()
        sm._ul_by_token, sm._last_tick_time, sm._consecutive_stale_reconnects = {}, None, 0
        sm._sync_option_subscriptions()
        return sm

    first = _make_strategy()
    first.on_entry_filled("CE")
    sm = session(first)
    sm._on_ticks(None, [{"instrument_token": 12345, "last_price": 280.0}])  # +40%: two 15% steps
    assert round(first.trailing_stop.sl_price, 2) == 214.0
    assert state.load_active_position()["highest_price"] == 280.0

    restarted = _make_strategy()  # fresh process: in-memory stop is gone
    restarted.on_entry_filled("CE")
    session(restarted)
    assert round(restarted.trailing_stop.sl_price, 2) == 214.0
