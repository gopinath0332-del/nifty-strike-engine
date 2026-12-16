"""
tests/test_portfolio.py
=======================
Tests for multi-strategy portfolio configuration, registry, multi-timeframe
SessionManager, Discord strategy embeds, and Firestore strategy_details.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

from config.settings import Settings, StrategyConfig
from src.candle_builder import Candle
from src.discord_notifier import DiscordNotifier
from src.firestore_service import FirestoreService
from src.session_manager import SessionManager
from src.strategies import build_portfolio


def _make_settings(strategies: list[StrategyConfig] | None = None) -> Settings:
    return Settings(
        kite_api_key="test_key",
        kite_api_secret="test_secret",
        kite_access_token="test_token",
        discord_webhook_url="https://discord.com/api/webhooks/test",
        live_order_placement=False,
        strategy_name="NIFTY_OPTIONS_BUY_V9",
        firestore_credentials_path="nonexistent.json",
        firestore_collection="nifty",
        lot_size=65,
        max_trades_per_day=1,
        product="NRML",
        strike_selection_mode="DELTA",
        target_delta=0.65,
        st_atr_period=10,
        st_factor=3.0,
        st_buffer_points=0.0,
        rsi_length=14,
        bb_length=20,
        bb_mult=2.0,
        log_level="INFO",
        candle_interval_minutes=5,
        entry_cutoff_time="14:45",
        eod_exit_time="15:20",
        enforce_market_hours=False,
        skip_first_candle=True,
        warmup_candles=250,
        portfolio_name="TEST_PORTFOLIO",
        portfolio_strategies=strategies or [],
    )


def test_default_portfolio_includes_strategy_1():
    s = _make_settings()
    assert len(s.portfolio_strategies) == 1
    assert s.portfolio_strategies[0].id == "strategy_1"
    assert s.portfolio_strategies[0].name == "NIFTY_OPTIONS_BUY_V9"
    assert s.portfolio_strategies[0].enabled is True


def test_build_portfolio_skips_disabled_strategies():
    strats = [
        StrategyConfig(id="strategy_1", name="NIFTY_OPTIONS_BUY_V9", enabled=True, timeframe_minutes=5),
        StrategyConfig(id="strategy_1_disabled", name="NIFTY_OPTIONS_BUY_V9", enabled=False, timeframe_minutes=15),
    ]
    s = _make_settings(strats)
    loaded = build_portfolio(s)
    assert len(loaded) == 1
    assert loaded[0].strategy_id == "strategy_1"


def test_session_manager_multi_timeframe_and_independent_slots(tmp_path):
    strats = [
        StrategyConfig(
            id="strategy_1",
            name="NIFTY_OPTIONS_BUY_V9",
            label="Strategy #1 (5m)",
            enabled=True,
            timeframe_minutes=5,
        ),
        StrategyConfig(
            id="strategy_1",
            name="NIFTY_OPTIONS_BUY_V9",
            label="Strategy #2 (15m)",
            enabled=True,
            timeframe_minutes=15,
        ),
    ]
    s = _make_settings(strats)
    mock_kite = MagicMock()
    mock_kite.historical_data.return_value = []
    mock_notifier = MagicMock()

    sm = SessionManager(
        settings=s,
        kite_client=mock_kite,
        notifier=mock_notifier,
    )
    assert len(sm._slots) == 2
    assert set(sm._candle_builders.keys()) == {5, 15}
    assert set(sm._candle_buffers.keys()) == {5, 15}
    # Both slots share the same portfolio PositionSizer
    assert sm._slots[0].order_manager._sizer is sm._slots[1].order_manager._sizer


def test_discord_notifier_includes_strategy_details():
    notifier = DiscordNotifier(webhook_url="", live_order_placement=False)
    sent_payloads: list[dict] = []
    notifier._send = lambda color, title, fields: sent_payloads.append(
        {"color": color, "title": title, "fields": fields}
    )

    now = datetime(2026, 11, 9, 10, 15, tzinfo=IST)
    notifier.ce_entry(
        symbol="NIFTY12NOV2624500CE",
        strike=24500,
        spot=24550.0,
        qty=65,
        candle_time=now,
        rsi=74.2,
        upper_bb=24510.0,
        r1=24520.0,
        entry_price=210.0,
        strategy_id="strategy_1",
        strategy_name="NIFTY_OPTIONS_BUY_V9",
        strategy_label="Strategy #1 — Base CE/PE Breakout",
        timeframe_minutes=5,
    )
    assert len(sent_payloads) == 1
    payload = sent_payloads[0]
    assert "Strategy #1 — Base CE/PE Breakout" in payload["title"]
    field_map = {name: val for name, val, _ in payload["fields"]}
    assert "Strategy" in field_map
    assert "Strategy #1 — Base CE/PE Breakout" in field_map["Strategy"]
    assert "5m" in field_map["Strategy"]

    notifier.exit_signal(
        symbol="NIFTY12NOV2624500CE",
        reason="ST Flip Exit",
        entry_price=210.0,
        exit_price=245.0,
        candle_time=now + timedelta(minutes=20),
        qty=65,
        strategy_id="strategy_1",
        strategy_name="NIFTY_OPTIONS_BUY_V9",
        strategy_label="Strategy #1 — Base CE/PE Breakout",
    )
    assert len(sent_payloads) == 2
    exit_payload = sent_payloads[1]
    assert "Strategy #1 — Base CE/PE Breakout" in exit_payload["title"]
    exit_fields = {name: val for name, val, _ in exit_payload["fields"]}
    assert "Strategy" in exit_fields


def test_firestore_record_entry_saves_strategy_details():
    fs = FirestoreService(credentials_path="nonexistent.json", collection_name="nifty")
    mock_db = MagicMock()
    fs._db = mock_db

    now = datetime(2026, 11, 9, 10, 15, tzinfo=IST)
    ok = fs.record_entry(
        trade_id="TRADE_strategy_1_20261109_101500_CE",
        strategy_name="NIFTY_OPTIONS_BUY_V9",
        symbol="NIFTY12NOV2624500CE",
        option_type="CE",
        strike=24500,
        spot_price=24550.0,
        lot_size=65,
        entry_time=now,
        entry_price=210.0,
        indicators={"rsi": 74.2, "bull_trend": True, "bear_trend": False},
        live_trade=False,
        strategy_id="strategy_1",
        strategy_label="Strategy #1 — Base CE/PE Breakout",
        strategy_description="5m Supertrend + RSI + BB + Pivot breakout",
        timeframe_minutes=5,
        portfolio_name="NIFTY_PORTFOLIO_V1",
    )
    assert ok is True
    doc_call = mock_db.collection.return_value.document.return_value.set
    doc_call.assert_called_once()
    saved = doc_call.call_args[0][0]
    assert saved["strategy_id"] == "strategy_1"
    assert saved["strategy_name"] == "NIFTY_OPTIONS_BUY_V9"
    assert saved["strategy_details"]["id"] == "strategy_1"
    assert saved["strategy_details"]["label"] == "Strategy #1 — Base CE/PE Breakout"
    assert saved["strategy_details"]["timeframe_minutes"] == 5
    assert saved["strategy_details"]["portfolio_name"] == "NIFTY_PORTFOLIO_V1"
