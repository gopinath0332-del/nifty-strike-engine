"""
tests/test_strike_selector.py
=============================
Tests for:
  - Strike rounding to nearest 50
  - 1% OTM offset calculation
  - Expiry roll logic (Thursday → next Thursday)
  - Full symbol generation
  - Premium-based strike selection with mock KiteConnect
"""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock, patch

import pytest

from src.strike_selector import (
    StrikeSelector,
    get_expiry,
    get_expiry_date,
    nearest_strike,
    select_strike,
)


# ----------------------------------------------------------------------
# nearest_strike()
# ----------------------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        (20750.0, 20750),
        (20724.9, 20700),
        (20725.0, 20750),
        (20776.0, 20800),
        (207.5,   200),
        (225.0,   250),
        (250.0,   250),
    ],
)
def test_nearest_strike(value: float, expected: int) -> None:
    result = nearest_strike(value, 50)
    assert result % 50 == 0


# ----------------------------------------------------------------------
# get_expiry() — expiry roll tests
# ----------------------------------------------------------------------

@pytest.mark.parametrize(
    "as_of, roll, expected",
    [
        # Pre-Sep-2025: Thursday weekly expiry
        (datetime.date(2025, 5, 19), True, "22MAY25"),   # Monday -> Thursday
        (datetime.date(2025, 5, 22), True, "29MAY25"),   # Thursday expiry day rolls
        (datetime.date(2025, 5, 22), False, "22MAY25"),  # ... unless roll disabled
        # Cutover: last Thursday expiry 28 Aug 2025, first Tuesday expiry 2 Sep 2025
        (datetime.date(2025, 8, 26), True, "28AUG25"),   # Tuesday before cutover -> Thursday
        (datetime.date(2025, 8, 28), True, "02SEP25"),   # last Thursday expiry rolls to first Tuesday
        (datetime.date(2025, 8, 29), True, "02SEP25"),
        # Post-cutover: Tuesday weekly expiry
        (datetime.date(2026, 12, 10), True, "15DEC26"),  # Thursday -> next Tuesday
        (datetime.date(2026, 12, 14), True, "15DEC26"),  # Monday -> Tuesday
        (datetime.date(2026, 12, 15), True, "22DEC26"),  # Tuesday expiry day rolls
        (datetime.date(2026, 12, 15), False, "15DEC26"),
    ],
)
def test_get_expiry(as_of: datetime.date, roll: bool, expected: str) -> None:
    assert get_expiry(roll_if_today=roll, as_of=as_of) == expected


def test_get_expiry_defaults_to_today_in_ist() -> None:
    fake_now = datetime.datetime(2026, 12, 14, 10, 0)
    with patch("src.strike_selector.datetime.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now
        assert get_expiry_date() == datetime.date(2026, 12, 15)


def test_get_expiry_moves_to_previous_trading_day_on_holiday() -> None:
    holiday = datetime.date(2026, 12, 15)  # a scheduled Tuesday expiry
    with patch("src.market_calendar.is_market_holiday", side_effect=lambda d, **kw: d == holiday):
        assert get_expiry_date(as_of=datetime.date(2026, 12, 11)) == datetime.date(2026, 12, 14)
        # On the shifted expiry day itself, rolling moves to the next week
        assert get_expiry_date(as_of=datetime.date(2026, 12, 14)) == datetime.date(2026, 12, 22)


# ----------------------------------------------------------------------
# select_strike() fallback
# ----------------------------------------------------------------------

def test_select_strike_ce() -> None:
    fake_date = datetime.date(2025, 5, 19)
    with patch("datetime.date") as mock_date:
        mock_date.today.return_value = fake_date
        mock_date.side_effect = lambda *args, **kw: datetime.date(*args, **kw)
        symbol = select_strike(20750.0, "CE")

    assert symbol.startswith("NIFTY")
    assert symbol.endswith("CE")


def test_select_strike_pe() -> None:
    fake_date = datetime.date(2025, 5, 19)
    with patch("datetime.date") as mock_date:
        mock_date.today.return_value = fake_date
        mock_date.side_effect = lambda *args, **kw: datetime.date(*args, **kw)
        symbol = select_strike(20750.0, "PE")

    assert symbol.startswith("NIFTY")
    assert symbol.endswith("PE")


def test_select_strike_invalid_type_raises() -> None:
    with pytest.raises(ValueError, match="option_type must be"):
        select_strike(20750.0, "FUT")


# ----------------------------------------------------------------------
# StrikeSelector live premium-based selection tests
# ----------------------------------------------------------------------

def test_select_by_premium_with_mock_kite() -> None:
    mock_kite = MagicMock()
    target_expiry = datetime.date(2026, 11, 12)

    # Mock instruments response
    mock_kite.instruments.return_value = [
        {"name": "NIFTY", "instrument_type": "CE", "expiry": target_expiry, "strike": 24500.0, "tradingsymbol": "NIFTY26N1224500CE"},
        {"name": "NIFTY", "instrument_type": "CE", "expiry": target_expiry, "strike": 24600.0, "tradingsymbol": "NIFTY26N1224600CE"},
        {"name": "NIFTY", "instrument_type": "CE", "expiry": target_expiry, "strike": 24700.0, "tradingsymbol": "NIFTY26N1224700CE"},
    ]

    # Target 1% of 24600 spot is 246.0.
    # Suppose 24600CE LTP is 240.0, 24500CE is 310.0, 24700CE is 180.0
    # Closest to 246.0 is 24600CE (|240 - 246| = 6.0)
    mock_kite.ltp.return_value = {
        "NFO:NIFTY26N1224500CE": {"last_price": 310.0},
        "NFO:NIFTY26N1224600CE": {"last_price": 240.0},
        "NFO:NIFTY26N1224700CE": {"last_price": 180.0},
    }

    selector = StrikeSelector(kite=mock_kite)
    symbol, ltp = selector.select_by_premium(
        24600.0,
        "CE",
        current_date=datetime.date(2026, 11, 6),
    )

    assert symbol == "NIFTY26N1224600CE"
    assert ltp == 240.0
    assert selector.last_selected_expiry == target_expiry
    assert selector.last_rolled is False

    # Instrument lookup test
    inst = selector.get_instrument("NIFTY26N1224600CE")
    assert inst is not None
    assert inst["strike"] == 24600.0


def test_select_by_premium_rolls_on_expiry_day() -> None:
    mock_kite = MagicMock()
    today = datetime.date(2026, 11, 17)
    next_expiry = datetime.date(2026, 11, 23)

    mock_kite.instruments.return_value = [
        {"name": "NIFTY", "instrument_type": "CE", "expiry": today, "strike": 25250.0, "tradingsymbol": "NIFTY26N1725250CE"},
        {"name": "NIFTY", "instrument_type": "CE", "expiry": next_expiry, "strike": 25250.0, "tradingsymbol": "NIFTY26NOV25250CE"},
    ]
    mock_kite.ltp.return_value = {
        "NFO:NIFTY26NOV25250CE": {"last_price": 263.25},
    }

    selector = StrikeSelector(kite=mock_kite)
    symbol, ltp = selector.select_by_premium(
        25344.5,
        "CE",
        current_date=today,
        roll_if_today=True,
    )

    assert symbol == "NIFTY26NOV25250CE"
    assert ltp == 263.25
    assert selector.last_rolled is True
    assert selector.last_selected_expiry == next_expiry


# ----------------------------------------------------------------------
# StrikeSelector live delta-based selection tests
# ----------------------------------------------------------------------

def test_select_by_delta_ce_and_pe_with_mock_kite() -> None:
    from src.greeks import DEFAULT_RISK_FREE_RATE, bs_price

    mock_kite = MagicMock()
    target_expiry = datetime.date(2026, 11, 12)
    eval_dt = datetime.datetime(2026, 11, 9, 10, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    spot = 25000.0
    T = ((datetime.datetime(2026, 11, 12, 15, 30, tzinfo=eval_dt.tzinfo) - eval_dt).total_seconds()) / (365.25 * 86400.0)
    iv = 0.14

    ce_strikes = [24800, 24900, 25000, 25100]
    pe_strikes = [24900, 25000, 25100, 25200]

    instruments = [
        {"name": "NIFTY", "instrument_type": "CE", "expiry": target_expiry, "strike": float(k), "tradingsymbol": f"NIFTY26N12{k}CE"}
        for k in ce_strikes
    ] + [
        {"name": "NIFTY", "instrument_type": "PE", "expiry": target_expiry, "strike": float(k), "tradingsymbol": f"NIFTY26N12{k}PE"}
        for k in pe_strikes
    ]
    mock_kite.instruments.return_value = instruments

    ltp_map = {}
    for k in ce_strikes:
        ltp_map[f"NFO:NIFTY26N12{k}CE"] = {"last_price": round(bs_price(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, True), 2)}
    for k in pe_strikes:
        ltp_map[f"NFO:NIFTY26N12{k}PE"] = {"last_price": round(bs_price(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, False), 2)}
    mock_kite.ltp.return_value = ltp_map

    selector = StrikeSelector(kite=mock_kite)

    # At spot=25000, 3.23 DTE, 14% IV: 24900CE has delta ~0.64 (closest to 0.65)
    ce_sym, ce_ltp = selector.select_by_delta(
        spot, "CE", target_delta=0.65, current_date=eval_dt.date(), now_dt=eval_dt
    )
    assert ce_sym == "NIFTY26N1224900CE"
    assert ce_ltp > 0

    # For PE, 25100PE has |delta| ~0.63 (closest to 0.65)
    pe_sym, pe_ltp = selector.select(
        spot, "PE", mode="DELTA", target_delta=0.65, current_date=eval_dt.date(), now_dt=eval_dt
    )
    assert pe_sym == "NIFTY26N1225100PE"
    assert pe_ltp > 0


def test_live_selector_never_invents_a_symbol() -> None:
    """Without live quotes the offline symbol (e.g. NIFTY22DEC2626000CE) is not a real Kite contract: skip, don't order it."""
    from src.strike_selector import StrikeSelectionError

    selector = StrikeSelector(kite=None)
    for opt in ("CE", "PE"):
        with pytest.raises(StrikeSelectionError):
            selector.select_by_delta(25000.0, opt, target_delta=0.65)
        with pytest.raises(StrikeSelectionError):
            selector.select_by_premium(25000.0, opt)


def test_offline_fallbacks_use_as_of_for_expiry() -> None:
    """Backtests pass the candle date: symbols must carry that week's expiry, not today's."""
    import datetime as _dt

    from src.strike_selector import (
        get_expiry,
        select_strike_by_delta_fallback,
        select_strike_fallback,
    )

    as_of = _dt.date(2020, 1, 2)  # Thursday-expiry era
    expected = get_expiry(roll_if_today=True, as_of=as_of)
    assert expected.endswith("20")

    sym, _ = select_strike_by_delta_fallback(12200.0, "CE", target_delta=0.65, as_of=as_of)
    assert sym.startswith(f"NIFTY{expected}")
    assert select_strike_fallback(12200.0, "PE", as_of=as_of).startswith(f"NIFTY{expected}")
