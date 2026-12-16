"""
tests/test_sensex_narrow_cpr_strategy.py
========================================
Unit tests for Strategy #8 (SENSEX_NARROW_CPR_CE_V1): the RSI band, Williams %R
and narrow-CPR entry filters on top of the Strategy #7 rules.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import zoneinfo

import pandas as pd

from config.settings import StrategyConfig, _load_yaml_settings
from src.candle_builder import Candle
from src.strategies import MomentumBreakoutCEStrategy, create_strategy

IST = zoneinfo.ZoneInfo("Asia/Kolkata")
OK = {"bull_trend": True, "bear_trend": False, "rsi": 75.0, "r1": 100.0, "s1": 50.0,
      "upper_bb": 100.0, "lower_bb": 50.0, "cpr_width_pct": 0.1, "williams_r": -5.0}


def _candle(hour: int = 10, minute: int = 0, close: float = 110.0) -> Candle:
    dt = datetime(2026, 3, 10, hour, minute, tzinfo=IST)
    return Candle(timestamp=dt.astimezone(timezone.utc), open=close, high=close, low=close, close=close, volume=1)


def _strategy(sid: str = "strategy_8") -> MomentumBreakoutCEStrategy:
    cfg = next(StrategyConfig(**s) for s in _load_yaml_settings()["portfolio_strategies"] if s["id"] == sid)
    s = create_strategy(cfg)
    assert isinstance(s, MomentumBreakoutCEStrategy)
    return s


def _enters(**over: object) -> bool:
    return _strategy().evaluate(_candle(), {**OK, **over}).ce_entry


def test_config() -> None:
    s = _strategy()
    p = s.config.params
    assert s.name == "SENSEX_NARROW_CPR_CE_V1" and p["underlying"] == "SENSEX"
    assert (s.timeframe_minutes, s.config.entry_cutoff_time, s.config.eod_exit_time) == (5, "14:45", "15:20")
    assert (p["st_atr_period"], p["st_factor"], p["bb_length"], p["bb_mult"]) == (10, 1.5, 20, 2.5)
    assert (p["rsi_length"], p["rsi_overbought"], p["rsi_max"]) == (14, 68.0, 80.0)
    assert (p["williams_r_length"], p["williams_r_threshold"], p["cpr_narrow_threshold"]) == (14, -10.0, 0.2)
    assert p["roll_if_expiry_day"] is False and p["entry_start_time"] == "09:15"
    assert (s.config.strike_selection_mode, s.config.target_delta) == ("DELTA", 0.55)
    assert p["initial_sl_pct"] == 0.15 and not p.get("tsl_trigger_pct")  # fixed stop, no trailing
    assert s.config.enabled


def test_all_conditions_enter() -> None:
    assert _strategy().evaluate(_candle(9, 15), OK).ce_entry


def test_rsi_band_68_to_80_exclusive() -> None:
    assert _enters(rsi=68.1) and _enters(rsi=79.9)
    assert not _enters(rsi=68.0) and not _enters(rsi=80.0) and not _enters(rsi=None)


def test_williams_r_above_minus_10() -> None:
    assert _enters(williams_r=-9.9) and _enters(williams_r=0.0)
    assert not _enters(williams_r=-10.0) and not _enters(williams_r=None)


def test_cpr_narrow_at_or_below_0_2() -> None:
    assert _enters(cpr_width_pct=0.2)
    assert not _enters(cpr_width_pct=0.2001) and not _enters(cpr_width_pct=None)


def test_v9_conditions_still_required() -> None:
    assert not _enters(bull_trend=False)
    assert not _enters(upper_bb=120.0)  # close 110 not above BB
    assert not _enters(r1=120.0)        # close 110 not above R1


def test_option_stop_loss_at_15_pct() -> None:
    s = _strategy()
    s.on_entry_filled("CE", entry_price=300.0)
    assert not s.on_option_tick(256.0)[0]
    assert s.on_option_tick(255.0)[0]  # exactly 15% below 300


def test_exit_on_supertrend_flip_and_never_pe() -> None:
    s = _strategy()
    s.on_entry_filled("CE")
    r = s.evaluate(_candle(11, 0), {**OK, "bull_trend": False, "bear_trend": True})
    assert r.exit_ce and not r.pe_entry


def test_compute_indicators_adds_williams_r_only_when_configured() -> None:
    start = datetime(2026, 3, 9, 9, 15, tzinfo=IST)
    rows = []
    for i in range(150):
        ts = start + timedelta(minutes=5 * (i % 75)) + timedelta(days=i // 75)
        c = 80000.0 + i
        rows.append({"datetime": ts, "date": ts.date(), "open": c, "high": c + 5, "low": c - 5, "close": c, "volume": 0})
    df = pd.DataFrame(rows)
    _, ind8 = _strategy().compute_indicators(df.copy())
    _, ind7 = _strategy("strategy_7").compute_indicators(df.copy())
    assert ind8["williams_r"] is not None and -100.0 <= ind8["williams_r"] <= 0.0
    assert "williams_r" not in ind7


def test_strategy_7_unaffected_by_new_filters() -> None:
    s7 = _strategy("strategy_7")
    ind = {**OK, "rsi": 85.0, "cpr_width_pct": 5.0}
    ind.pop("williams_r")
    assert s7.evaluate(_candle(), ind).ce_entry


def test_strategies_7_and_8_sharing_one_sensex_contract_restore_and_sell_own_qty(tmp_path) -> None:
    """#7 and #8 each hold 20 of the same BFO contract (broker shows 40): each restores and sells only its 20."""
    from unittest.mock import MagicMock

    from src.order_manager import OrderManager
    from src.signal_engine import SignalEngine
    from src.state_manager import StateManager

    sym = "SENSEX26DEC1784500CE"
    kite = MagicMock()
    kite.positions.return_value = {"net": [{"tradingsymbol": sym, "product": "NRML", "quantity": 40, "average_price": 300.0}]}
    kite.place_order.return_value = "OID"
    kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 330.0}]
    kite.ltp.return_value = {f"BFO:{sym}": {"last_price": 330.0}}

    oms = {}
    for sid in ("strategy_7", "strategy_8"):
        sm = StateManager(state_file=str(tmp_path / f"active_position_{sid}.json"))
        sm.record_entry(trade_id=sid, symbol=sym, option_type="CE", entry_price=300.0,
                        entry_time=datetime.now(tz=IST), qty=20, spot_price=84500.0, product="NRML")
        engine = SignalEngine(state_manager=sm)
        om = OrderManager(kite=kite, signal_engine=engine, notifier=MagicMock(), live_order_placement=True,
                          lot_size=20, strategy_id=sid, underlying="SENSEX")
        sm.reconcile(kite=kite, order_manager=om, signal_engine=engine, live_mode=True,
                     adopt_orphans=False, check_broker_traded_today=False, exclude_symbols={sym})
        assert om.open_symbol == sym and om._qty == 20  # recorded position kept even though the sibling owns the symbol
        oms[sid] = om

    oms["strategy_7"].handle_exit("ST Flip Exit")
    assert oms["strategy_8"].open_symbol == sym  # #8 still manages its own 20 after #7 exits
    oms["strategy_8"].handle_exit("EOD 15:20 Exit")
    sells = [c.kwargs for c in kite.place_order.call_args_list if c.kwargs.get("transaction_type") == "SELL"]
    assert [(s["exchange"], s["quantity"], s["tag"]) for s in sells] == [("BFO", 20, "strategy7"), ("BFO", 20, "strategy8")]
