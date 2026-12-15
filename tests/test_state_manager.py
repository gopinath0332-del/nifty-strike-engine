"""
tests/test_state_manager.py
===========================
Unit tests for StateManager, active position lifecycle (create on entry, remove on exit),
and crash recovery reconciliation.
"""

from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import MagicMock
import json
import os
import pytest

from src.state_manager import StateManager
from src.signal_engine import SignalEngine
from src.order_manager import OrderManager

IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture
def temp_state_file(tmp_path):
    return str(tmp_path / "active_position.json")


@pytest.fixture
def state_mgr(temp_state_file):
    return StateManager(state_file=temp_state_file)


def test_file_not_present_by_default(state_mgr, temp_state_file):
    assert not os.path.exists(temp_state_file)
    assert state_mgr.load_active_position() is None


def test_create_file_on_entry_and_remove_on_exit(state_mgr, temp_state_file):
    now = datetime(2026, 11, 9, 10, 0, tzinfo=IST)
    
    # 1. Entry: File must be created
    state_mgr.record_entry(
        trade_id="TRADE_TEST_1",
        symbol="NIFTY12NOV2624600CE",
        option_type="CE",
        entry_price=245.50,
        entry_time=now,
        qty=65,
        spot_price=24600.0,
    )

    assert os.path.exists(temp_state_file)
    loaded = state_mgr.load_active_position()
    assert loaded is not None
    assert loaded["symbol"] == "NIFTY12NOV2624600CE"
    assert loaded["entry_price"] == 245.50

    # 2. Exit: File must be completely removed from disk
    state_mgr.record_exit()
    assert not os.path.exists(temp_state_file)
    assert state_mgr.load_active_position() is None


def test_stale_file_removed_on_new_day(state_mgr, temp_state_file):
    # Write a stale date state (yesterday)
    yesterday_str = "2026-11-05"
    stale_state = {
        "date": yesterday_str,
        "symbol": "NIFTY_OLD_CE",
        "entry_price": 200.0,
    }
    state_mgr.save_state(stale_state)
    assert os.path.exists(temp_state_file)

    engine = SignalEngine()
    order_mgr = MagicMock()

    result = state_mgr.reconcile(
        kite=None,
        order_manager=order_mgr,
        signal_engine=engine,
        live_mode=False,
    )

    assert result["status"] == "fresh_day"
    assert not os.path.exists(temp_state_file)
    assert engine.trade_today == 0
    assert engine.position is None


def test_reconcile_simulation_open_position(state_mgr, temp_state_file):
    now = datetime.now(tz=IST)

    state_mgr.record_entry(
        trade_id="SIM_TRADE_1",
        symbol="NIFTY12NOV2624600CE",
        option_type="CE",
        entry_price=250.0,
        entry_time=now,
        qty=65,
        spot_price=24600.0,
    )
    assert os.path.exists(temp_state_file)

    engine = SignalEngine(state_manager=state_mgr)
    order_mgr = OrderManager(
        kite=MagicMock(),
        signal_engine=engine,
        notifier=MagicMock(),
        live_order_placement=False,
        state_manager=state_mgr,
    )

    # Reconcile on restart
    result = state_mgr.reconcile(
        kite=None,
        order_manager=order_mgr,
        signal_engine=engine,
        live_mode=False,
    )

    assert result["status"] == "recovered_simulation_position"
    assert engine.position == "CE"
    assert engine.trade_today == 1
    assert order_mgr.open_symbol == "NIFTY12NOV2624600CE"
    assert order_mgr.entry_price == 250.0


def test_reconcile_live_open_position_on_broker(state_mgr, temp_state_file):
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [
            {
                "tradingsymbol": "NIFTY12NOV2624600CE",
                "exchange": "NFO",
                "product": "MIS",
                "quantity": 65,
                "average_price": 248.50,
            }
        ]
    }

    # Pre-record entry
    state_mgr.record_entry(
        trade_id="LIVE_TRADE_1",
        symbol="NIFTY12NOV2624600CE",
        option_type="CE",
        entry_price=248.50,
        entry_time=datetime.now(tz=IST),
        qty=65,
        spot_price=24600.0,
    )

    engine = SignalEngine(state_manager=state_mgr)
    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=MagicMock(),
        live_order_placement=True,
        state_manager=state_mgr,
    )

    result = state_mgr.reconcile(
        kite=mock_kite,
        order_manager=order_mgr,
        signal_engine=engine,
        live_mode=True,
        notifier=MagicMock(),
    )

    assert result["status"] == "recovered_live_position"
    assert engine.position == "CE"
    assert engine.trade_today == 1
    assert order_mgr.open_symbol == "NIFTY12NOV2624600CE"
    assert order_mgr.entry_price == 248.50


def test_reconcile_live_position_closed_on_broker_removes_file(state_mgr, temp_state_file):
    # State file exists, but broker returns quantity = 0
    state_mgr.record_entry(
        trade_id="TRADE_OFFLINE",
        symbol="NIFTY12NOV2624600CE",
        option_type="CE",
        entry_price=248.50,
        entry_time=datetime.now(tz=IST),
        qty=65,
        spot_price=24600.0,
    )
    assert os.path.exists(temp_state_file)

    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [
            {
                "tradingsymbol": "NIFTY12NOV2624600CE",
                "exchange": "NFO",
                "product": "MIS",
                "quantity": 0,  # closed on Kite!
                "day_buy_quantity": 65,
                "average_price": 248.50,
            }
        ]
    }

    engine = SignalEngine(state_manager=state_mgr)
    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=MagicMock(),
        live_order_placement=True,
        state_manager=state_mgr,
    )

    result = state_mgr.reconcile(
        kite=mock_kite,
        order_manager=order_mgr,
        signal_engine=engine,
        live_mode=True,
        notifier=MagicMock(),
    )

    assert result["status"] == "closed_externally"
    # File must be deleted
    assert not os.path.exists(temp_state_file)
    assert engine.position is None
    assert engine.trade_today == 1
    assert order_mgr.open_symbol is None


def test_reconcile_live_restart_after_exit_no_file(state_mgr, temp_state_file):
    # No file on disk (already deleted on exit)
    assert not os.path.exists(temp_state_file)

    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [
            {
                "tradingsymbol": "NIFTY12NOV2624600CE",
                "exchange": "NFO",
                "product": "MIS",
                "quantity": 0,
                "day_buy_quantity": 65,  # trade was executed today
                "average_price": 248.50,
            }
        ]
    }

    engine = SignalEngine(state_manager=state_mgr)
    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=MagicMock(),
        live_order_placement=True,
        state_manager=state_mgr,
    )

    result = state_mgr.reconcile(
        kite=mock_kite,
        order_manager=order_mgr,
        signal_engine=engine,
        live_mode=True,
        notifier=MagicMock(),
    )

    assert result["status"] == "synced"
    assert result["trade_today"] == 1
    assert engine.trade_today == 1
    assert engine.position is None
    assert not os.path.exists(temp_state_file)


def test_reconcile_adopts_orphan_nrml_product(state_mgr, temp_state_file):
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [
            {
                "tradingsymbol": "NIFTY26D0125900CE",
                "exchange": "NFO",
                "product": "NRML",
                "quantity": 65,
                "average_price": 260.75,
            }
        ]
    }

    engine = SignalEngine(state_manager=state_mgr)
    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=MagicMock(),
        live_order_placement=True,
        state_manager=state_mgr,
    )

    result = state_mgr.reconcile(
        kite=mock_kite,
        order_manager=order_mgr,
        signal_engine=engine,
        live_mode=True,
        notifier=MagicMock(),
    )

    assert result["status"] == "orphan_position_adopted"
    assert order_mgr.open_product == "NRML"
    loaded = state_mgr.load_active_position()
    assert loaded is not None
    assert loaded["product"] == "NRML"


def test_two_strategies_sharing_one_broker_position_each_restore_own_qty(tmp_path):
    """S2 and S4 each bought 65 of the same contract (broker shows 130): each must sell only its 65."""
    sym = "NIFTY12NOV2624600CE"
    kite = MagicMock()
    kite.positions.return_value = {"net": [{"tradingsymbol": sym, "product": "NRML", "quantity": 130, "average_price": 250.0}]}

    restored = {}
    for sid in ("strategy_2", "strategy_4"):
        sm = StateManager(state_file=str(tmp_path / f"active_position_{sid}.json"))
        sm.record_entry(trade_id=sid, symbol=sym, option_type="CE", entry_price=250.0,
                        entry_time=datetime.now(tz=IST), qty=65, spot_price=24600.0, product="NRML")
        engine = SignalEngine(state_manager=sm)
        om = OrderManager(kite=kite, signal_engine=engine, notifier=MagicMock(), live_order_placement=True)
        sm.reconcile(kite=kite, order_manager=om, signal_engine=engine, live_mode=True,
                     adopt_orphans=False, check_broker_traded_today=False)
        restored[sid] = om._qty

    assert restored == {"strategy_2": 65, "strategy_4": 65}


def test_orphan_adoption_skips_contract_owned_by_another_strategy(tmp_path):
    """Strategy 1 (no state file) must not adopt Strategy 2's open position at startup."""
    sym = "NIFTY12NOV2624600CE"
    kite = MagicMock()
    kite.positions.return_value = {"net": [{"tradingsymbol": sym, "product": "NRML", "quantity": 65, "average_price": 250.0}]}
    sm = StateManager(state_file=str(tmp_path / "active_position_strategy_1.json"))
    engine = SignalEngine(state_manager=sm)
    om = OrderManager(kite=kite, signal_engine=engine, notifier=MagicMock(), live_order_placement=True)

    result = sm.reconcile(kite=kite, order_manager=om, signal_engine=engine, live_mode=True,
                          adopt_orphans=True, check_broker_traded_today=False, exclude_symbols={sym})

    assert result["status"] == "synced"
    assert om.open_symbol is None and engine.position is None
    assert sm.load_active_position() is None


def _tagged_kite(sym, orders, broker_qty):
    kite = MagicMock()
    kite.orders.return_value = [
        {"tag": tag, "tradingsymbol": sym, "transaction_type": side, "filled_quantity": qty, "average_price": 250.0}
        for tag, side, qty in orders
    ]
    kite.positions.return_value = {"net": [{"tradingsymbol": sym, "product": "NRML", "quantity": broker_qty,
                                            "average_price": 250.0}]} if broker_qty else {"net": []}
    return kite


def _reconcile(tmp_path, sid, kite, **kw):
    sm = StateManager(state_file=str(tmp_path / f"active_position_{sid}.json"))
    engine = SignalEngine(state_manager=sm)
    om = OrderManager(kite=kite, signal_engine=engine, notifier=MagicMock(), live_order_placement=True)
    result = sm.reconcile(kite=kite, order_manager=om, signal_engine=engine, live_mode=True,
                          check_broker_traded_today=False, order_tag=sid.replace("_", ""), **kw)
    return result, om, engine, sm


def test_lost_state_file_rebuilt_from_tagged_orders_and_not_adopted_by_strategy_1(tmp_path):
    sym = "NIFTY12NOV2624600CE"
    kite = _tagged_kite(sym, [("strategy2", "BUY", 65), ("strategy4", "BUY", 65)], broker_qty=130)

    # Strategy 1 runs first with orphan adoption on: both lots belong to tagged strategies
    r1, om1, _, _ = _reconcile(tmp_path, "strategy_1", kite, adopt_orphans=True)
    assert r1["status"] == "synced" and om1.open_symbol is None

    r4, om4, eng4, sm4 = _reconcile(tmp_path, "strategy_4", kite, adopt_orphans=False)
    assert r4["status"] == "recovered_from_tagged_orders"
    assert (om4.open_symbol, om4._qty, om4.entry_price, eng4.position) == (sym, 65, 250.0, "CE")
    assert sm4.load_active_position()["qty"] == 65


def test_tagged_round_trip_today_blocks_a_second_trade(tmp_path):
    kite = _tagged_kite("NIFTY12NOV2624600CE", [("strategy4", "BUY", 65), ("strategy4", "SELL", 65)], broker_qty=0)
    result, om, engine, _ = _reconcile(tmp_path, "strategy_4", kite, adopt_orphans=False)
    assert result["status"] == "synced" and om.open_symbol is None
    assert engine.trade_today == 1


def test_tag_found_only_in_tags_list_still_rebuilds_position(tmp_path):
    sym = "NIFTY12NOV2624600CE"
    kite = _tagged_kite(sym, [], broker_qty=65)
    kite.orders.return_value = [{"tag": None, "tags": ["mktp", "mktp:2.00", "strategy4"], "tradingsymbol": sym,
                                 "transaction_type": "BUY", "filled_quantity": 65, "average_price": 250.0}]
    result, om, _, _ = _reconcile(tmp_path, "strategy_4", kite, adopt_orphans=False)
    assert result["status"] == "recovered_from_tagged_orders" and om._qty == 65


def test_kite_system_tags_do_not_block_orphan_adoption(tmp_path):
    """A manual order Kite tagged 'mktp' is still an orphan, not another strategy's position."""
    sym = "NIFTY12NOV2624600CE"
    kite = _tagged_kite(sym, [], broker_qty=65)
    kite.orders.return_value = [{"tag": None, "tags": ["mktp"], "tradingsymbol": sym,
                                 "transaction_type": "BUY", "filled_quantity": 65, "average_price": 250.0}]
    result, om, _, _ = _reconcile(tmp_path, "strategy_1", kite, adopt_orphans=True)
    assert result["status"] == "orphan_position_adopted" and om.open_symbol == sym


def _yesterday_position(state_mgr, symbol: str) -> None:
    state_mgr.record_entry(trade_id="T_YDAY", symbol=symbol, option_type="CE", entry_price=300.0,
                           entry_time=datetime.now(tz=IST), qty=20, spot_price=80000.0, product="NRML")
    pos = state_mgr.load_active_position()
    pos["date"] = (datetime.now(tz=IST).date() - timedelta(days=1)).isoformat()
    state_mgr.save_state(pos)


def test_live_stale_file_still_open_at_broker_is_readopted(state_mgr, temp_state_file):
    """An NRML position carried overnight (failed EOD sell, Pi down) must not be forgotten next morning."""
    sym = "SENSEX26D1780000CE"  # SENSEX: the blind orphan scan is NIFTY-only, so only this path can save it
    _yesterday_position(state_mgr, sym)
    kite = MagicMock()
    kite.positions.return_value = {"net": [{"tradingsymbol": sym, "product": "NRML", "quantity": 20, "average_price": 300.0}]}
    engine, om, notifier = SignalEngine(), MagicMock(), MagicMock()

    result = state_mgr.reconcile(kite=kite, order_manager=om, signal_engine=engine, live_mode=True, notifier=notifier)

    assert result["status"] == "recovered_live_position"
    assert engine.position == "CE"
    assert om.restore_state.call_args.kwargs["symbol"] == sym
    assert os.path.exists(temp_state_file)
    assert "OVERNIGHT" in notifier.info.call_args.args[0]


def test_live_stale_file_closed_at_broker_is_a_fresh_day(state_mgr, temp_state_file):
    _yesterday_position(state_mgr, "NIFTY12NOV2624600CE")
    kite = MagicMock()
    kite.positions.return_value = {"net": []}
    engine = SignalEngine()

    result = state_mgr.reconcile(kite=kite, order_manager=MagicMock(), signal_engine=engine, live_mode=True)

    assert result["status"] == "fresh_day"
    assert engine.trade_today == 0  # yesterday's trade must not block today's entries
    assert not os.path.exists(temp_state_file)
