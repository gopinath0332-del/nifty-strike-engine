"""
tests/test_order_manager.py
===========================
Unit tests for OrderManager, including margin pre-check and order placement safety.
"""

from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock
import pytest

from src.order_manager import OrderManager
from src.signal_engine import SignalEngine

IST = timezone(timedelta(hours=5, minutes=30))


def test_margin_sufficient_places_live_order():
    mock_kite = MagicMock()
    mock_kite.margins.return_value = {
        "available": {
            "live_balance": 50000.0,
            "cash": 50000.0,
        }
    }
    mock_kite.place_order.return_value = "ORDER_12345"
    mock_kite.orders.return_value = [{"order_id": "ORDER_12345", "average_price": 245.0}]

    mock_notifier = MagicMock()
    mock_state_mgr = MagicMock()
    engine = SignalEngine()

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=True,
        state_manager=mock_state_mgr,
    )

    now = datetime(2026, 11, 9, 10, 0, tzinfo=IST)
    indicators = {"rsi": 75.0, "upper_bb": 24500.0, "r1": 24520.0}

    # Estimated premium 245 * 65 = ~15,925 required (50,000 available)
    order_mgr._buy(
        symbol="NIFTY12NOV2624600CE",
        option_type="CE",
        spot=24550.0,
        candle_time=now,
        indicators=indicators,
        estimated_ltp=245.0,
    )

    mock_kite.place_order.assert_called_once()
    mock_notifier.margin_insufficient.assert_not_called()
    assert order_mgr.open_symbol == "NIFTY12NOV2624600CE"
    assert engine.position == "CE"
    mock_state_mgr.record_entry.assert_called_once()


def test_margin_insufficient_aborts_live_order():
    mock_kite = MagicMock()
    mock_kite.margins.return_value = {
        "available": {
            "live_balance": 5000.0,  # Only 5,000 available!
            "cash": 5000.0,
        }
    }
    mock_kite.order_margins.return_value = [{"total": 15925.0}]

    mock_notifier = MagicMock()
    mock_state_mgr = MagicMock()
    engine = SignalEngine()

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=True,
        state_manager=mock_state_mgr,
    )

    now = datetime(2026, 11, 9, 10, 0, tzinfo=IST)
    indicators = {"rsi": 75.0, "upper_bb": 24500.0, "r1": 24520.0}

    # Estimated premium 245 * 65 = ~15,925 required (only 5,000 available)
    order_mgr._buy(
        symbol="NIFTY12NOV2624600CE",
        option_type="CE",
        spot=24550.0,
        candle_time=now,
        indicators=indicators,
        estimated_ltp=245.0,
    )

    # Must NOT call place_order
    mock_kite.place_order.assert_not_called()
    # Must dispatch margin alert
    mock_notifier.margin_insufficient.assert_called_once_with(
        symbol="NIFTY12NOV2624600CE",
        side="BUY",
        required_margin=pytest.approx(15925.0),
        available_balance=5000.0,
        qty=65,
    )
    # State remains clean
    assert order_mgr.open_symbol is None
    assert engine.position is None
    mock_state_mgr.record_entry.assert_not_called()


def test_margin_api_error_failsafe():
    mock_kite = MagicMock()
    # Kite margins API throws exception
    mock_kite.margins.side_effect = RuntimeError("Kite API margin endpoint timeout")
    mock_kite.place_order.return_value = "ORDER_9999"
    mock_kite.orders.return_value = [{"order_id": "ORDER_9999", "average_price": 240.0}]

    mock_notifier = MagicMock()
    engine = SignalEngine()

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=True,
    )

    now = datetime(2026, 11, 9, 10, 0, tzinfo=IST)
    order_mgr._buy(
        symbol="NIFTY12NOV2624600CE",
        option_type="CE",
        spot=24550.0,
        candle_time=now,
        indicators={},
        estimated_ltp=240.0,
    )

    # Order still executes (failsafe on margin API timeout)
    mock_kite.place_order.assert_called_once()
    assert order_mgr.open_symbol == "NIFTY12NOV2624600CE"


def test_simulation_mode_does_not_abort_on_low_margin():
    mock_kite = MagicMock()
    mock_kite.margins.return_value = {
        "available": {
            "live_balance": 0.0,
        }
    }

    mock_notifier = MagicMock()
    engine = SignalEngine()

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=False,  # Simulation
    )

    now = datetime(2026, 11, 9, 10, 0, tzinfo=IST)
    order_mgr._buy(
        symbol="NIFTY12NOV2624600CE",
        option_type="CE",
        spot=24550.0,
        candle_time=now,
        indicators={},
        estimated_ltp=245.0,
    )

    # In simulation, fill succeeds
    assert order_mgr.open_symbol == "NIFTY12NOV2624600CE"
    assert order_mgr.entry_price == 245.0
    assert engine.position == "CE"
    mock_notifier.margin_insufficient.assert_not_called()


def test_handle_exit_rejects_spot_as_option_exit_price():
    mock_kite = MagicMock()
    mock_notifier = MagicMock()
    engine = SignalEngine()
    engine.on_entry_filled("CE")

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=False,
    )
    order_mgr._open_symbol = "NIFTY26NOV25500CE"
    order_mgr._entry_price = 246.60

    # Kite LTP returns option last price 260.0
    mock_kite.ltp.return_value = {
        "NFO:NIFTY26NOV25500CE": {"last_price": 260.0}
    }

    # Pass 25765.90 as exit_price (accidentally spot index price)
    order_mgr.handle_exit(
        reason="EOD 15:00 Watchdog Exit",
        exit_price=25765.90,
        candle_time=datetime(2026, 11, 20, 15, 0, tzinfo=IST),
    )

    # Should have queried Kite for the NFO option LTP
    mock_kite.ltp.assert_called_with("NFO:NIFTY26NOV25500CE")
    # Notifier should receive the real option price (260.0), NOT 25765.90
    call_kwargs = mock_notifier.exit_signal.call_args[1]
    assert call_kwargs["exit_price"] == 260.0
    assert call_kwargs["entry_price"] == 246.60
    assert order_mgr.open_symbol is None


def test_record_sizing_weekly_and_monthly_strike_parsing():
    mock_kite = MagicMock()
    mock_sizer = MagicMock()
    mock_decision = MagicMock()
    mock_decision.action = "HOLD"
    mock_decision.total_trades = 1
    mock_decision.current_lots = 1
    mock_decision.recommended_lots = 1
    mock_decision.net_pnl = 0.0
    mock_decision.drawdown_pct = 0.0
    mock_decision.reason = "testing"
    mock_decision.headline = "HOLD"
    mock_sizer.evaluate.return_value = mock_decision

    engine = SignalEngine()

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=MagicMock(),
        lot_size=65,
        position_sizer=mock_sizer,
    )

    now = datetime(2026, 11, 20, 15, 0, tzinfo=IST)
    # 1. Weekly symbol
    order_mgr._record_and_evaluate_sizing(
        trade_id="T1",
        symbol="NIFTY26N1725050CE",
        entry_time=now,
        exit_time=now,
        entry_price=245.0,
        exit_price=260.0,
        exit_reason="ST Flip Exit",
        pnl=975.0,
        spot_price=25200.0,
    )
    rec1 = mock_sizer.save_live_trade.call_args_list[0][0][0]
    assert rec1["strike"] == 25050
    assert rec1["spot_price"] == 25200.0
    assert rec1["exit_price"] == 260.0

    # 2. Monthly symbol
    order_mgr._record_and_evaluate_sizing(
        trade_id="T2",
        symbol="NIFTY26NOV25250CE",
        entry_time=now,
        exit_time=now,
        entry_price=250.0,
        exit_price=270.0,
        exit_reason="ST Flip Exit",
        pnl=1300.0,
        spot_price=25350.0,
    )
    rec2 = mock_sizer.save_live_trade.call_args_list[1][0][0]
    assert rec2["strike"] == 25250
    assert rec2["spot_price"] == 25350.0
    assert rec2["exit_price"] == 270.0


def test_live_orders_pass_market_protection():
    mock_kite = MagicMock()
    mock_kite.positions.side_effect = [
        {"net": []},  # entry: nothing held yet
        {"net": [{"tradingsymbol": "NIFTY26D0125900CE", "quantity": 65, "product": "MIS"}]},
    ]
    mock_kite.margins.return_value = {"available": {"live_balance": 100000.0}}
    mock_kite.place_order.side_effect = ["BUY_1", "SELL_1"]
    mock_kite.orders.return_value = [
        {"order_id": "BUY_1", "average_price": 248.8},
        {"order_id": "SELL_1", "average_price": 265.0},
    ]

    engine = SignalEngine()
    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=MagicMock(),
        lot_size=65,
        live_order_placement=True,
        state_manager=MagicMock(),
    )

    now = datetime(2026, 11, 25, 11, 0, tzinfo=IST)
    order_mgr._buy(
        symbol="NIFTY26D0125900CE",
        option_type="CE",
        spot=25878.5,
        candle_time=now,
        indicators={"rsi": 77.6},
        estimated_ltp=248.8,
    )
    assert mock_kite.place_order.call_args_list[0].kwargs["market_protection"] == -1

    mock_kite.positions.return_value = _held("NIFTY26D0125900CE")
    order_mgr.handle_exit(reason="ST Flip Exit", candle_time=now, spot=25900.0)
    assert mock_kite.place_order.call_args_list[1].kwargs["market_protection"] == -1


def test_live_buy_adopts_existing_manual_position_and_skips_duplicate():
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [
            {
                "tradingsymbol": "NIFTY26D0125900CE",
                "quantity": 65,
                "average_price": 252.5,
                "product": "MIS",
            }
        ]
    }
    mock_notifier = MagicMock()
    mock_state_mgr = MagicMock()
    engine = SignalEngine()

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=True,
        state_manager=mock_state_mgr,
    )

    now = datetime(2026, 11, 25, 11, 5, tzinfo=IST)
    order_mgr._buy(
        symbol="NIFTY26D0125950CE",
        option_type="CE",
        spot=25907.9,
        candle_time=now,
        indicators={"rsi": 79.6},
        estimated_ltp=245.5,
    )

    mock_kite.place_order.assert_not_called()
    assert order_mgr.open_symbol == "NIFTY26D0125900CE"
    assert order_mgr.entry_price == 252.5
    assert engine.position == "CE"
    assert engine.trade_today == 1
    mock_state_mgr.record_entry.assert_called_once()
    mock_notifier.info.assert_called_once()


def test_handle_exit_uses_adopted_nrml_product_and_retries_fill_price():
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [
            {
                "tradingsymbol": "NIFTY26D0125900CE",
                "quantity": 65,
                "average_price": 260.75,
                "product": "NRML",
            }
        ]
    }
    mock_kite.place_order.return_value = "EXIT_NRML_1"
    # First orders() call has average_price=0 (not yet settled); second has 211.80
    mock_kite.orders.side_effect = [
        [{"order_id": "EXIT_NRML_1", "status": "OPEN", "average_price": 0}],
        [{"order_id": "EXIT_NRML_1", "status": "COMPLETE", "average_price": 211.80}],
    ]

    mock_notifier = MagicMock()
    engine = SignalEngine()
    engine.on_entry_filled("CE")

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=True,
        state_manager=MagicMock(),
    )
    order_mgr.restore_state(
        symbol="NIFTY26D0125900CE",
        entry_price=260.75,
        trade_id="ORPHAN_2026-11-25_CE",
        qty=65,
        product="NRML",
    )

    order_mgr.handle_exit(
        reason="ST Flip Exit",
        candle_time=datetime(2026, 11, 25, 12, 35, tzinfo=IST),
        spot=25811.30,
    )

    assert mock_kite.place_order.call_args.kwargs["product"] == "NRML"
    assert mock_kite.place_order.call_args.kwargs["market_protection"] == -1
    exit_kwargs = mock_notifier.exit_signal.call_args.kwargs
    assert exit_kwargs["exit_price"] == 211.80
    assert order_mgr.open_product == "MIS"  # Reset to default after exit


def test_configured_nrml_product_used_for_entry_state_and_reset():
    mock_kite = MagicMock()
    mock_kite.margins.return_value = {"available": {"live_balance": 100000.0}}
    mock_kite.positions.side_effect = [
        {"net": []},  # entry: nothing held yet
        {"net": [{"tradingsymbol": "NIFTY26NOV25000CE", "quantity": 65, "product": "NRML"}]},
    ]
    mock_kite.place_order.side_effect = ["BUY_NRML_1", "EXIT_NRML_1"]
    mock_kite.orders.side_effect = [
        [{"order_id": "BUY_NRML_1", "status": "COMPLETE", "average_price": 150.0}],
        [{"order_id": "EXIT_NRML_1", "status": "COMPLETE", "average_price": 180.0}],
    ]
    mock_kite.ltp.return_value = {"NFO:NIFTY26NOV25000CE": {"last_price": 150.0}}

    mock_state = MagicMock()
    engine = SignalEngine()
    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=MagicMock(),
        lot_size=65,
        live_order_placement=True,
        state_manager=mock_state,
        product="NRML",
    )
    order_mgr._strike_selector = MagicMock()
    order_mgr._strike_selector.select.return_value = ("NIFTY26NOV25000CE", 150.0)
    order_mgr._strike_selector.get_instrument.return_value = None

    order_mgr.handle_ce_entry(
        spot=25000.0,
        candle_time=datetime(2026, 11, 25, 10, 0, tzinfo=IST),
        indicators={"rsi": 75.0, "upper_bb": 24980.0, "r1": 24950.0},
    )

    assert mock_kite.place_order.call_args_list[0].kwargs["product"] == "NRML"
    assert mock_state.record_entry.call_args.kwargs["product"] == "NRML"
    assert order_mgr.open_product == "NRML"

    mock_kite.positions.return_value = _held("NIFTY26NOV25000CE", product="NRML")
    order_mgr.handle_exit(
        reason="EOD 15:20 Exit",
        candle_time=datetime(2026, 11, 25, 15, 25, tzinfo=IST),
        spot=25050.0,
    )

    assert mock_kite.place_order.call_args_list[1].kwargs["product"] == "NRML"
    assert order_mgr.open_product == "NRML"


def test_calculate_options_charges_matches_zerodha_contract_note():
    from src.position_sizer import PositionSizer

    charges = PositionSizer.calculate_options_charges(
        buy_value=195.0 * 65,
        sell_value=261.0 * 65,
    )
    assert charges == {
        "brokerage": 40.0,
        "stt": 25.45,
        "exchange": 10.53,
        "sebi": 0.03,
        "stamp": 0.0,
        "gst": 9.10,
        "total": 85.11,
    }


def test_discord_exit_signal_includes_full_fee_structure():
    from src.discord_notifier import DiscordNotifier
    from src.position_sizer import PositionSizer

    notifier = DiscordNotifier(webhook_url="https://discord.example/webhook")
    notifier._send = MagicMock()

    charges = PositionSizer.calculate_options_charges(195.0 * 65, 261.0 * 65)
    notifier.exit_signal(
        symbol="NIFTY26D0125750CE",
        reason="EOD 15:00 Watchdog Exit",
        entry_price=195.0,
        exit_price=261.0,
        candle_time=datetime(2026, 11, 30, 15, 0, tzinfo=IST),
        qty=65,
        charges=charges,
    )

    notifier._send.assert_called_once()
    send_kwargs = notifier._send.call_args.kwargs
    assert "4,204.89" in send_kwargs["title"]
    fields = {name: val for name, val, _ in send_kwargs["fields"]}
    assert "4,204.89" in fields["Net Trade P&L"]
    assert "4,290.00" in fields["Net Trade P&L"]
    fee_field_name = "Fee Structure (Total: ₹85.11)"
    assert fee_field_name in fields
    for item in ("**Brokerage:** ₹40.00", "**STT:** ₹25.45", "**Exchange Txn Fee:** ₹10.53", "**SEBI Turnover Fee:** ₹0.03", "**Stamp Duty:** ₹0.00", "**GST (18%):** ₹9.10"):
        assert item in fields[fee_field_name]


def test_order_manager_exit_passes_charges_to_discord_and_firestore():
    mock_kite = MagicMock()
    mock_kite.ltp.return_value = {"NFO:NIFTY26D0125750CE": {"last_price": 261.0}}
    mock_notifier = MagicMock()
    mock_firestore = MagicMock()
    engine = SignalEngine()
    engine.on_entry_filled("CE")

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=False,
        firestore_service=mock_firestore,
    )
    order_mgr.restore_state(
        symbol="NIFTY26D0125750CE",
        entry_price=195.0,
        trade_id="TRADE_20261130_093000_CE",
        qty=65,
    )

    order_mgr.handle_exit(
        reason="EOD 15:00 Watchdog Exit",
        candle_time=datetime(2026, 11, 30, 15, 0, tzinfo=IST),
    )

    notify_kwargs = mock_notifier.exit_signal.call_args.kwargs
    assert notify_kwargs["charges"]["total"] == 85.11

    fs_kwargs = mock_firestore.record_exit.call_args.kwargs
    assert fs_kwargs["gross_pnl"] == 4290.0
    assert fs_kwargs["pnl"] == 4204.89
    assert fs_kwargs["charges"]["total"] == 85.11


def test_order_manager_fetches_charges_from_kite_virtual_contract_note():
    mock_kite = MagicMock()
    mock_kite.ltp.return_value = {"NFO:NIFTY26D0125750CE": {"last_price": 261.0}}
    mock_kite.get_virtual_contract_note.return_value = [
        {
            "tradingsymbol": "NIFTY26D0125750CE",
            "charges": {
                "brokerage": 20.0,
                "transaction_tax": 0.0,
                "exchange_turnover_charge": 4.50,
                "sebi_turnover_charge": 0.01,
                "stamp_duty": 0.0,
                "gst": {"cgst": 2.205, "sgst": 2.205, "igst": 0.0, "total": 4.41},
                "total": 28.93,
            },
        },
        {
            "tradingsymbol": "NIFTY26D0125750CE",
            "charges": {
                "brokerage": 20.0,
                "transaction_tax": 25.45,
                "exchange_turnover_charge": 6.03,
                "sebi_turnover_charge": 0.02,
                "stamp_duty": 0.0,
                "gst": {"cgst": 2.345, "sgst": 2.345, "igst": 0.0, "total": 4.69},
                "total": 56.18,
            },
        },
    ]

    mock_notifier = MagicMock()
    mock_firestore = MagicMock()
    engine = SignalEngine()
    engine.on_entry_filled("CE")

    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=mock_notifier,
        lot_size=65,
        live_order_placement=False,
        firestore_service=mock_firestore,
    )
    order_mgr.restore_state(
        symbol="NIFTY26D0125750CE",
        entry_price=195.0,
        trade_id="TRADE_20261130_093000_CE",
        qty=65,
    )

    order_mgr.handle_exit(
        reason="EOD 15:00 Watchdog Exit",
        candle_time=datetime(2026, 11, 30, 15, 0, tzinfo=IST),
    )

    mock_kite.get_virtual_contract_note.assert_called_once()
    fs_kwargs = mock_firestore.record_exit.call_args.kwargs
    assert fs_kwargs["charges"]["source"] == "kite_contract_note"
    assert fs_kwargs["charges"]["buy_charges"] == 28.93
    assert fs_kwargs["charges"]["sell_charges"] == 56.18
    assert fs_kwargs["charges"]["total"] == 85.11
    assert fs_kwargs["pnl"] == 4204.89








def test_multi_strategy_buy_ignores_sibling_broker_position():
    """With several strategies, an open position owned by another strategy must not be adopted."""
    kite = MagicMock()
    kite.positions.return_value = {"net": [{"tradingsymbol": "NIFTY12NOV2624500CE", "product": "NRML",
                                            "quantity": 65, "average_price": 300.0, "day_buy_quantity": 65}]}
    kite.margins.return_value = {"available": {"live_balance": 50000.0}}
    kite.place_order.return_value = "ORDER_S4"
    kite.orders.return_value = [{"order_id": "ORDER_S4", "average_price": 245.0}]
    engine = SignalEngine()
    om = OrderManager(kite=kite, signal_engine=engine, notifier=MagicMock(), lot_size=65,
                      live_order_placement=True, state_manager=MagicMock(), broker_sync=False)

    om._buy(symbol="NIFTY12NOV2624600CE", option_type="CE", spot=24550.0,
            candle_time=datetime(2026, 11, 9, 10, 0, tzinfo=IST), indicators={}, estimated_ltp=245.0)

    kite.place_order.assert_called_once()
    assert om.open_symbol == "NIFTY12NOV2624600CE" and om.entry_price == 245.0


def test_buy_and_sell_orders_carry_strategy_tag():
    kite = MagicMock()
    kite.margins.return_value = {"available": {"live_balance": 50000.0}}
    kite.place_order.side_effect = ["BUY_1", "SELL_1"]
    kite.orders.return_value = [{"order_id": "BUY_1", "average_price": 245.0}, {"order_id": "SELL_1", "average_price": 260.0}]
    kite.positions.return_value = {"net": []}
    om = OrderManager(kite=kite, signal_engine=SignalEngine(), notifier=MagicMock(), lot_size=65,
                      live_order_placement=True, state_manager=MagicMock(), strategy_id="strategy_4", broker_sync=False)

    om._buy(symbol="NIFTY12NOV2624600CE", option_type="CE", spot=24550.0,
            candle_time=datetime(2026, 11, 9, 10, 0, tzinfo=IST), indicators={}, estimated_ltp=245.0)
    kite.positions.return_value = _held("NIFTY12NOV2624600CE")
    om.handle_exit(reason="ST Flip Exit")

    assert [c.kwargs["tag"] for c in kite.place_order.call_args_list] == ["strategy4", "strategy4"]


def _held(symbol: str, qty: int = 65, product: str = "") -> dict:
    """Kite positions reply once our buy filled: the broker holds the contract."""
    return {"net": [{"tradingsymbol": symbol, "quantity": qty, "product": product}]}


def _tagged_live_om(place_order_effects):
    kite = MagicMock()
    kite.margins.return_value = {"available": {"live_balance": 50000.0}}
    kite.place_order.side_effect = place_order_effects
    kite.orders.return_value = [{"order_id": "BUY_1", "average_price": 245.0}, {"order_id": "SELL_2", "average_price": 260.0}]
    kite.positions.return_value = {"net": []}
    om = OrderManager(kite=kite, signal_engine=SignalEngine(), notifier=MagicMock(), lot_size=65,
                      live_order_placement=True, state_manager=MagicMock(), strategy_id="strategy_4", broker_sync=False)
    om._buy(symbol="NIFTY12NOV2624600CE", option_type="CE", spot=24550.0,
            candle_time=datetime(2026, 11, 9, 10, 0, tzinfo=IST), indicators={}, estimated_ltp=245.0)
    kite.positions.return_value = _held("NIFTY12NOV2624600CE")
    return kite, om


def test_exit_rejected_for_tag_is_retried_without_tag():
    from kiteconnect.exceptions import InputException

    kite, om = _tagged_live_om(["BUY_1", InputException("Invalid `tag`"), "SELL_2"])
    om.handle_exit(reason="ST Flip Exit")

    assert [c.kwargs["tag"] for c in kite.place_order.call_args_list] == ["strategy4", "strategy4", None]
    assert om.open_symbol is None


def test_exit_network_error_is_not_retried_untagged():
    """A timeout may still have placed the sell, so retrying could sell twice."""
    from kiteconnect.exceptions import NetworkException

    kite, om = _tagged_live_om(["BUY_1", NetworkException("timeout")])
    om.handle_exit(reason="ST Flip Exit")

    assert kite.place_order.call_count == 2
    assert om.open_symbol == "NIFTY12NOV2624600CE"


def test_rejected_buy_records_no_position():
    """A rejected buy must not create a position, or the exit would sell an option we never bought."""
    kite = MagicMock()
    kite.margins.return_value = {"available": {"live_balance": 50000.0}}
    kite.place_order.return_value = "BUY_1"
    kite.orders.return_value = [{"order_id": "BUY_1", "status": "REJECTED", "average_price": 0,
                                 "status_message": "Quantity exceeds freeze limit"}]
    engine, state, notify = SignalEngine(), MagicMock(), MagicMock()
    om = OrderManager(kite=kite, signal_engine=engine, notifier=notify, lot_size=65,
                      live_order_placement=True, state_manager=state, broker_sync=False)

    om._buy(symbol="NIFTY12NOV2624600CE", option_type="CE", spot=24550.0,
            candle_time=datetime(2026, 11, 9, 10, 0, tzinfo=IST), indicators={}, estimated_ltp=245.0)

    assert om.open_symbol is None and engine.position is None
    state.record_entry.assert_not_called()
    assert "freeze limit" in notify.error.call_args.args[0]


def test_rejected_sell_keeps_position_open():
    kite, om = _tagged_live_om(["BUY_1", "SELL_2"])
    kite.orders.return_value = [{"order_id": "SELL_2", "status": "REJECTED", "status_message": "Price band"}]

    assert om.handle_exit(reason="ST Flip Exit") is False

    assert om.open_symbol == "NIFTY12NOV2624600CE"
    assert om._engine.position == "CE"
    assert "STILL OPEN" in om._notify.error.call_args.args[0]


def test_two_threads_exiting_together_send_one_sell():
    """Candle, EOD watchdog and stop-loss threads may all exit at once: only one SELL may reach Kite."""
    import threading
    import time as _t

    kite, om = _tagged_live_om(["BUY_1"])
    sells = []

    def slow_sell(**kw):
        sells.append(kw["transaction_type"])
        _t.sleep(0.2)  # network latency: the window the race needs
        return "SELL_2"

    kite.place_order.side_effect = slow_sell
    results = []
    threads = [threading.Thread(target=lambda: results.append(om.handle_exit(reason=r))) for r in ("ST Flip Exit", "EOD 15:10 Watchdog Exit")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sells == ["SELL"]
    assert results == [True, True] and om.open_symbol is None


def test_exit_skips_sell_when_broker_already_flat():
    """An earlier SELL whose response was lost (or a manual close) left nothing to sell: selling again opens a short."""
    kite, om = _tagged_live_om(["BUY_1", "SELL_2"])
    kite.positions.return_value = {"net": [{"tradingsymbol": "NIFTY12NOV2624600CE", "quantity": 0}]}

    assert om.handle_exit(reason="EOD 15:10 Watchdog Exit") is True

    assert kite.place_order.call_count == 1  # only the BUY
    assert om.open_symbol is None and om._engine.position is None
    assert "skipped" in om._notify.error.call_args.args[0]


def test_fixed_mode_orders_strategy_lots():
    mock_kite = MagicMock()
    mock_kite.margins.return_value = {"available": {"live_balance": 100000.0, "cash": 100000.0}}
    mock_kite.place_order.return_value = "ORDER_1"
    mock_kite.orders.return_value = [{"order_id": "ORDER_1", "average_price": 245.0}]
    order_mgr = OrderManager(
        kite=mock_kite, signal_engine=SignalEngine(), notifier=MagicMock(), lot_size=65,
        live_order_placement=True, state_manager=MagicMock(), lots=2,
    )
    order_mgr._buy(
        symbol="NIFTY12NOV2624600CE", option_type="CE", spot=24550.0,
        candle_time=datetime(2026, 11, 9, 10, 0, tzinfo=IST),
        indicators={"rsi": 75.0, "upper_bb": 24500.0, "r1": 24520.0}, estimated_ltp=245.0,
    )
    assert mock_kite.place_order.call_args.kwargs["quantity"] == 130


def _live_order_mgr_holding_pe(mock_kite, notifier=None, state=None):
    engine = SignalEngine()
    engine.on_entry_filled("PE")
    order_mgr = OrderManager(
        kite=mock_kite,
        signal_engine=engine,
        notifier=notifier or MagicMock(),
        lot_size=65,
        live_order_placement=True,
        state_manager=state or MagicMock(),
        product="NRML",
    )
    order_mgr.restore_state(
        symbol="NIFTY26D2225950PE", entry_price=284.0, trade_id="T_PE", qty=65, product="NRML"
    )
    return order_mgr, engine


def test_exit_skips_sell_when_position_closed_manually_at_broker():
    # 2026-12-16 incident: position closed in Kite at 15:17, EOD watchdog must not SELL (naked short).
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [{"tradingsymbol": "NIFTY26D2225950PE", "quantity": 0, "product": "NRML"}]
    }
    mock_kite.orders.return_value = [
        {"tradingsymbol": "NIFTY26D2225950PE", "transaction_type": "BUY", "status": "COMPLETE", "average_price": 284.0},
        {"tradingsymbol": "NIFTY26D2225950PE", "transaction_type": "SELL", "status": "COMPLETE", "average_price": 326.05},
    ]
    notifier, state = MagicMock(), MagicMock()
    order_mgr, engine = _live_order_mgr_holding_pe(mock_kite, notifier, state)

    order_mgr.handle_exit(reason="EOD 15:20 Watchdog Exit", candle_time=datetime(2026, 12, 16, 15, 20, tzinfo=IST))

    mock_kite.place_order.assert_not_called()
    assert order_mgr.open_symbol is None
    assert engine.position is None
    state.record_exit.assert_called_once()
    exit_kwargs = notifier.exit_signal.call_args.kwargs
    assert exit_kwargs["exit_price"] == 326.05
    assert "closed at broker" in exit_kwargs["reason"]


def test_exit_not_sent_when_broker_positions_unavailable():
    mock_kite = MagicMock()
    mock_kite.positions.side_effect = Exception("network down")
    order_mgr, _ = _live_order_mgr_holding_pe(mock_kite)

    order_mgr.handle_exit(reason="EOD 15:20 Watchdog Exit")

    mock_kite.place_order.assert_not_called()
    assert order_mgr.open_symbol == "NIFTY26D2225950PE"  # kept, watchdog retries


def test_exit_sells_at_most_broker_quantity():
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [{"tradingsymbol": "NIFTY26D2225950PE", "quantity": 30, "product": "NRML"}]
    }
    mock_kite.place_order.return_value = "SELL_1"
    mock_kite.orders.return_value = [{"order_id": "SELL_1", "status": "COMPLETE", "average_price": 300.0}]
    order_mgr, _ = _live_order_mgr_holding_pe(mock_kite)

    order_mgr.handle_exit(reason="ST Flip Exit")

    assert mock_kite.place_order.call_args.kwargs["quantity"] == 30
    assert order_mgr._notify.exit_signal.call_args.kwargs["qty"] == 30


def test_repeated_exit_failures_dedupe_alerts_and_back_off():
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [{"tradingsymbol": "NIFTY26D2225950PE", "quantity": 65, "product": "NRML"}]
    }
    mock_kite.place_order.side_effect = Exception("Insufficient funds")
    notifier = MagicMock()
    order_mgr, _ = _live_order_mgr_holding_pe(mock_kite, notifier)

    for _ in range(10):  # watchdog fires every 5s
        order_mgr.handle_exit(reason="EOD 15:20 Watchdog Exit")

    assert mock_kite.place_order.call_count == 3  # then backs off for 60s
    assert notifier.error.call_count == 2  # first failure + "check manually"
    assert order_mgr.open_symbol == "NIFTY26D2225950PE"


def test_exit_without_funds_is_not_sent_alerts_once_and_never_retries():
    # 2026-12-16: SELL needed ~3 lakh margin with ~1.9 lakh available; exchange rejected it 18 times.
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [{"tradingsymbol": "NIFTY26D2225950PE", "quantity": 65, "product": "NRML"}]
    }
    mock_kite.order_margins.return_value = [{"total": 300098.34}]
    mock_kite.margins.return_value = {"available": {"live_balance": 190222.0}}
    notifier = MagicMock()
    order_mgr, _ = _live_order_mgr_holding_pe(mock_kite, notifier)

    for _ in range(10):  # watchdog fires every 5s
        order_mgr.handle_exit(reason="EOD 15:20 Watchdog Exit")

    mock_kite.place_order.assert_not_called()
    notifier.margin_insufficient.assert_called_once()
    assert notifier.margin_insufficient.call_args.kwargs["side"] == "SELL"
    notifier.error.assert_not_called()
    assert mock_kite.order_margins.call_count == 1  # blocked for the day, no re-check


def test_closing_sell_with_zero_margin_is_placed():
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [{"tradingsymbol": "NIFTY26D2225950PE", "quantity": 65, "product": "NRML"}]
    }
    mock_kite.order_margins.return_value = [{"total": 0.0}]  # Kite nets the held long
    mock_kite.margins.return_value = {"available": {"live_balance": 1000.0}}
    mock_kite.place_order.return_value = "SELL_1"
    mock_kite.orders.return_value = [{"order_id": "SELL_1", "status": "COMPLETE", "average_price": 300.0}]
    order_mgr, _ = _live_order_mgr_holding_pe(mock_kite)

    order_mgr.handle_exit(reason="ST Flip Exit")

    mock_kite.place_order.assert_called_once()
    assert mock_kite.order_margins.call_args.args[0][0]["transaction_type"] == "SELL"
    assert order_mgr.open_symbol is None
