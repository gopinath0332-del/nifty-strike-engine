"""
tests/test_sensex_live.py
=========================
Live Sensex support (Strategy #7): BFO strike selection, order routing, crash recovery
and index-tick routing. Everything is mocked: no broker, Discord or Firestore calls.
"""

from __future__ import annotations

import datetime as dt
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from src.order_manager import OrderManager
from src.signal_engine import SignalEngine
from src.state_manager import StateManager
from src.strike_selector import StrikeSelectionError, StrikeSelector
from tests.test_session_manager import _mock_premarket_datetime, _mock_settings

IST = timezone(timedelta(hours=5, minutes=30))
TODAY = dt.date(2026, 12, 15)


def _bfo_instruments() -> list[dict]:
    out = []
    for k in range(78000, 83100, 100):
        out.append({"name": "SENSEX", "instrument_type": "CE", "tradingsymbol": f"SENSEX26D1{k}CE",
                    "expiry": dt.date(2026, 12, 17), "strike": float(k), "lot_size": 20,
                    "instrument_token": 9000000 + k})
    out.append({"name": "BANKEX", "instrument_type": "CE", "tradingsymbol": "BANKEX26D1760000CE",
                "expiry": dt.date(2026, 12, 17), "strike": 60000.0, "lot_size": 30, "instrument_token": 1})
    return out


def _kite_with_chain(prices: dict[str, float] | None = None) -> MagicMock:
    kite = MagicMock()
    kite.instruments.return_value = _bfo_instruments()

    def ltp(keys):
        return {k: {"last_price": (prices or {}).get(k, max(0.05, 500 + (80000 - float(k.split("SENSEX26D1")[1][:-2])) * 0.5))}
                for k in keys}

    kite.ltp.side_effect = ltp
    return kite


def test_selector_uses_bfo_sensex_and_nearest_absolute_premium() -> None:
    kite = _kite_with_chain()
    sel = StrikeSelector(kite=kite, underlying="SENSEX")
    sym, ltp = sel.select(80000.0, "CE", mode="PREMIUM", current_date=TODAY, roll_if_today=False, target_premium=500.0)
    kite.instruments.assert_called_once_with("BFO")
    assert sym == "SENSEX26D180000CE" and ltp == 500.0
    assert all(k.startswith("BFO:") for k in kite.ltp.call_args[0][0])
    assert sel.get_instrument(sym)["lot_size"] == 20
    assert sel.get_instrument("BANKEX26D1760000CE") is None  # other BFO names are filtered out


def test_selector_trades_expiry_day_contract_when_not_rolling() -> None:
    kite = _kite_with_chain()
    kite.instruments.return_value += [{**i, "expiry": dt.date(2026, 12, 24)} for i in _bfo_instruments()[:1]]
    sel = StrikeSelector(kite=kite, underlying="SENSEX")
    assert sel.get_target_expiry(current_date=dt.date(2026, 12, 17), roll_if_today=False) == dt.date(2026, 12, 17)
    assert sel.get_target_expiry(current_date=dt.date(2026, 12, 17), roll_if_today=True) == dt.date(2026, 12, 24)


def test_sensex_selector_never_falls_back_to_a_nifty_symbol() -> None:
    kite = MagicMock()
    kite.instruments.return_value = []
    with pytest.raises(StrikeSelectionError):
        StrikeSelector(kite=kite, underlying="SENSEX").select(
            80000.0, "CE", mode="PREMIUM", target_premium=500.0)
    far = _kite_with_chain({f"BFO:SENSEX26D1{k}CE": 900.0 for k in range(78000, 83100, 100)})
    with pytest.raises(StrikeSelectionError, match="25% off"):
        StrikeSelector(kite=far, underlying="SENSEX").select(
            80000.0, "CE", mode="PREMIUM", current_date=TODAY, target_premium=500.0)


def test_nifty_selector_keeps_its_offline_fallback() -> None:
    sym, _ = StrikeSelector(kite=None).select(24500.0, "CE", mode="PREMIUM")
    assert sym.startswith("NIFTY")


def _sensex_om(kite: MagicMock, live: bool = True) -> tuple[OrderManager, MagicMock, SignalEngine]:
    notifier, engine = MagicMock(), SignalEngine()
    om = OrderManager(
        kite=kite, signal_engine=engine, notifier=notifier, lot_size=20, live_order_placement=live,
        state_manager=MagicMock(), strike_selector=StrikeSelector(kite=kite, underlying="SENSEX"),
        underlying="SENSEX", target_premium=500.0, roll_if_expiry_day=False,
        strike_selection_mode="PREMIUM", product="NRML", strategy_id="strategy_7",
    )
    return om, notifier, engine


def test_live_entry_and_exit_go_to_bfo_with_instrument_lot_size() -> None:
    kite = _kite_with_chain()
    kite.margins.return_value = {"available": {"live_balance": 1e6, "cash": 1e6}}
    kite.place_order.return_value = "O1"
    kite.orders.return_value = [{"order_id": "O1", "average_price": 498.0}]
    kite.positions.return_value = {"net": []}
    om, notifier, engine = _sensex_om(kite)
    om._base_qty = 65  # even if settings carried the NIFTY lot, the instrument's 20 wins

    om.handle_ce_entry(spot=80000.0, candle_time=datetime(2026, 12, 15, 10, 0, tzinfo=IST), indicators={"rsi": 71.0})
    buy = kite.place_order.call_args.kwargs
    assert (buy["exchange"], buy["quantity"], buy["transaction_type"]) == ("BFO", 20, "BUY")
    assert buy["tradingsymbol"].startswith("SENSEX") and om.open_symbol == buy["tradingsymbol"]
    assert notifier.ce_entry.call_args.kwargs["underlying"] == "SENSEX"

    kite.place_order.reset_mock()
    kite.positions.return_value = {"net": [{"tradingsymbol": om.open_symbol, "quantity": 20}]}  # bought, so held
    assert om.handle_exit("ST Flip Exit", candle_time=datetime(2026, 12, 15, 11, 0, tzinfo=IST), spot=80100.0)
    sell = kite.place_order.call_args.kwargs
    assert (sell["exchange"], sell["quantity"], sell["transaction_type"]) == ("BFO", 20, "SELL")
    # exit charges are asked for BFO, not NFO
    legs = kite.get_virtual_contract_note.call_args[0][0]
    assert {leg["exchange"] for leg in legs} == {"BFO"}


def test_failed_strike_selection_places_no_order() -> None:
    kite = MagicMock()
    kite.instruments.return_value = []
    om, notifier, _ = _sensex_om(kite)
    om.handle_ce_entry(spot=80000.0, candle_time=datetime(2026, 12, 15, 10, 0, tzinfo=IST), indicators={})
    kite.place_order.assert_not_called()
    notifier.error.assert_called_once()
    assert om.open_symbol is None


def test_sensex_lot_size_never_leaks_into_a_shared_sizer() -> None:
    from src.position_sizer import PositionSizer
    shared = PositionSizer(units_per_lot=65)
    om = OrderManager(kite=MagicMock(), signal_engine=SignalEngine(), notifier=MagicMock(), lot_size=20,
                      position_sizer=shared, underlying="SENSEX")
    om._sizer.units_per_lot = 20
    assert shared.units_per_lot == 65


def test_bse_fallback_charges_use_the_bse_rate() -> None:
    kite = MagicMock()
    kite.get_virtual_contract_note.side_effect = RuntimeError("down")
    om, _, _ = _sensex_om(kite)
    om._entry_price, om._qty = 500.0, 20
    assert om._fetch_trade_charges("SENSEX26D180000CE", 500.0, "NRML")["exchange"] == 6.5  # 0.0325% of Rs20,000


def test_crash_recovery_finds_a_sensex_position_but_blind_scans_stay_nifty_only(tmp_path) -> None:
    kite = MagicMock()
    kite.positions.return_value = {"net": [
        {"tradingsymbol": "SENSEX26D180000CE", "quantity": 20, "product": "NRML", "average_price": 500.0}]}
    sm = StateManager(state_file=str(tmp_path / "s.json"))
    assert sm._find_broker_open_position(kite, symbol="SENSEX26D180000CE")["quantity"] == 20
    assert sm._find_broker_open_position(kite) is None  # orphan adoption never grabs a Sensex position


def test_sensex_index_ticks_build_candles_and_route_to_the_sensex_strategy(monkeypatch) -> None:
    _mock_premarket_datetime(monkeypatch, datetime(2026, 11, 26, 10, 0, 0, tzinfo=IST))
    from src.session_manager import SessionManager
    kite = MagicMock()
    kite.historical_data.return_value = []
    sm = SessionManager(settings=_mock_settings(), kite_client=kite, notifier=MagicMock(),
                        firestore=MagicMock(), state_manager=MagicMock())
    sensex = [s for s in sm._slots if s.underlying == "SENSEX"]
    assert [s.strategy.strategy_id for s in sensex] == ["strategy_7", "strategy_8"]
    assert sm._ul_by_token == {265: "SENSEX"}
    assert sensex[0].order_manager._ul.exchange == "BFO"

    seen = []
    monkeypatch.setattr(sm, "_process_closed_candle", lambda c, tf, ul="NIFTY": seen.append((tf, ul, c.close)))
    t0 = datetime(2026, 11, 26, 9, 15, tzinfo=IST)
    for minutes, px in [(0, 80000.0), (2, 80050.0), (5, 80100.0)]:  # 3rd tick opens the next 5m candle
        sm._on_underlying_tick("SENSEX", {"last_price": px, "volume_traded": 0, "timestamp": t0 + timedelta(minutes=minutes)})
    import time as _t
    _t.sleep(0.2)  # candle processing runs in a thread
    assert sm._ul_spot["SENSEX"] == 80100.0 and sm._spot == 0.0  # NIFTY spot untouched
    assert seen == [(5, "SENSEX", 80050.0)]


def test_closed_sensex_candle_evaluates_only_sensex_slots_with_sensex_pivots_and_spot(monkeypatch) -> None:
    _mock_premarket_datetime(monkeypatch, datetime(2026, 11, 26, 10, 0, 0, tzinfo=IST))
    from src.candle_builder import Candle
    from src.session_manager import SessionManager
    kite = MagicMock()
    kite.historical_data.return_value = []
    sm = SessionManager(settings=_mock_settings(), kite_client=kite, notifier=MagicMock(),
                        firestore=MagicMock(), state_manager=MagicMock())
    slot = next(s for s in sm._slots if s.underlying == "SENSEX")
    pivots = {"pivot": 80000.0, "r1": 80500.0, "s1": 79500.0}
    sm._ul_pivots["SENSEX"], sm._ul_spot["SENSEX"], sm._spot = pivots, 80123.0, 24000.0
    t0 = datetime(2026, 11, 26, 9, 15, tzinfo=IST)
    for i in range(30):
        sm._ul_buffers[("SENSEX", 5)].append({"open": 80000.0, "high": 80010.0, "low": 79990.0, "close": 80000.0,
                                              "volume": 0.0, "timestamp": t0 + timedelta(minutes=5 * i), "date": t0.date()})
    slot.strategy.compute_indicators = MagicMock(return_value=(None, {"rsi": 72.0}))
    slot.strategy.evaluate = MagicMock(return_value=MagicMock(ce_entry=True, pe_entry=False, exit_ce=False, exit_pe=False, exit_reason=""))
    slot.order_manager.handle_ce_entry = MagicMock()
    others = [s for s in sm._slots if s.underlying != "SENSEX"]
    for o in others:
        o.strategy.evaluate = MagicMock()
    siblings = [s for s in sm._slots if s.underlying == "SENSEX" and s is not slot]  # strategy_8
    for o in siblings:
        o.strategy.compute_indicators = MagicMock(return_value=(None, {"rsi": 72.0}))
        o.strategy.evaluate = MagicMock(return_value=MagicMock(ce_entry=False, pe_entry=False, exit_ce=False, exit_pe=False, exit_reason=""))

    candle = Candle(timestamp=(t0 + timedelta(minutes=150)).astimezone(timezone.utc), open=80100.0, high=80200.0,
                    low=80050.0, close=80150.0, volume=0)
    sm._process_closed_candle(candle, 5, "SENSEX")

    assert slot.strategy.compute_indicators.call_args.kwargs["daily_pivots"] is pivots
    assert slot.order_manager.handle_ce_entry.call_args.kwargs["spot"] == 80123.0  # Sensex spot, not NIFTY's 24000
    assert all(o.strategy.evaluate.call_count == 0 for o in others)
    assert siblings and all(o.strategy.evaluate.call_count == 1 for o in siblings)  # every SENSEX slot sees the candle
    assert all(o.strategy.compute_indicators.call_args.kwargs["daily_pivots"] is pivots for o in siblings)


def _bs_chain(spot: float, iv: float = 0.14, only_from: float = 0.0) -> MagicMock:
    """BFO chain priced by Black-Scholes at ``iv`` for the 17 Dec 2026 expiry, as seen at 10:00 IST on 15 Dec."""
    from src.greeks import DEFAULT_RISK_FREE_RATE, bs_price
    t = (dt.datetime(2026, 12, 17, 15, 30) - dt.datetime(2026, 12, 15, 10, 0)).total_seconds() / (365.25 * 86400)
    kite = MagicMock()
    kite.instruments.return_value = _bfo_instruments()
    kite.ltp.side_effect = lambda keys: {
        k: {"last_price": round(bs_price(spot, float(k.split("SENSEX26D1")[1][:-2]), t, DEFAULT_RISK_FREE_RATE, iv, True), 2)}
        for k in keys if float(k.split("SENSEX26D1")[1][:-2]) >= only_from}
    return kite


def test_sensex_delta_selection_picks_the_half_delta_strike_on_bfo() -> None:
    kite = _bs_chain(80000.0)
    sel = StrikeSelector(kite=kite, underlying="SENSEX")
    sym, ltp = sel.select(80000.0, "CE", mode="DELTA", target_delta=0.50, current_date=TODAY, roll_if_today=False,
                          now_dt=datetime(2026, 12, 15, 10, 0, tzinfo=IST))
    strike = int(sym.removeprefix("SENSEX26D1").removesuffix("CE"))
    assert abs(strike - 80000) <= 300 and ltp > 0  # delta 0.50 is at the money
    assert all(k.startswith("BFO:") for k in kite.ltp.call_args[0][0])


def test_sensex_delta_selection_scans_wider_than_nifty_and_refuses_an_off_target_strike() -> None:
    # Only strikes 3,000+ points out of the money are quoted: nothing near delta 0.50 exists, so no entry.
    far = _bs_chain(80000.0, only_from=83000.0)
    with pytest.raises(StrikeSelectionError, match="0.15 off"):
        StrikeSelector(kite=far, underlying="SENSEX").select(
            80000.0, "CE", mode="DELTA", target_delta=0.50, current_date=TODAY, roll_if_today=False,
            now_dt=datetime(2026, 12, 15, 10, 0, tzinfo=IST))
    # The scan reaches 5% of spot (4,000 points), beyond NIFTY's fixed 1,500.
    kite = _bs_chain(80000.0)
    StrikeSelector(kite=kite, underlying="SENSEX").select(
        80000.0, "CE", mode="DELTA", target_delta=0.50, current_date=TODAY, now_dt=datetime(2026, 12, 15, 10, 0, tzinfo=IST))
    strikes = [float(k.split("SENSEX26D1")[1][:-2]) for k in kite.ltp.call_args[0][0]]
    assert max(strikes) - 80000 > 1500


def test_order_manager_buys_the_delta_strike_for_a_delta_mode_strategy() -> None:
    kite = _bs_chain(80000.0)
    kite.margins.return_value = {"available": {"live_balance": 1e6, "cash": 1e6}}
    kite.place_order.return_value = "O1"
    kite.orders.return_value = [{"order_id": "O1", "average_price": 480.0}]
    kite.positions.return_value = {"net": []}
    om = OrderManager(kite=kite, signal_engine=SignalEngine(), notifier=MagicMock(), lot_size=20, live_order_placement=True,
                      state_manager=MagicMock(), strike_selector=StrikeSelector(kite=kite, underlying="SENSEX"),
                      underlying="SENSEX", strike_selection_mode="DELTA", target_delta=0.50, roll_if_expiry_day=False,
                      product="NRML", strategy_id="strategy_7")
    om.handle_ce_entry(spot=80000.0, candle_time=datetime(2026, 12, 15, 10, 0, tzinfo=IST), indicators={"rsi": 71.0})
    buy = kite.place_order.call_args.kwargs
    assert buy["exchange"] == "BFO" and buy["quantity"] == 20
    assert abs(int(buy["tradingsymbol"].removeprefix("SENSEX26D1").removesuffix("CE")) - 80000) <= 300
