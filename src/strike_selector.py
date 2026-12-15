"""
src/strike_selector.py
======================
Selects the correct NIFTY weekly option contract symbol.

Selection Modes:
  1. Delta-Based Strike (Default Live Mode with KiteConnect):
     - Scans option chain candidate strikes around ATM via Kite LTP batch API.
     - Computes Black-Scholes IV & Delta for each strike from live LTP.
     - Picks the strike whose |Delta| is closest to target_delta (default 0.65).
  2. Premium-Based Strike (Legacy Live Mode with KiteConnect):
     - Calculates target premium = 1% of NIFTY spot price (e.g. 24,650 spot -> ~246.50 target premium).
     - Identifies target weekly expiry (current week; rolls to next week if today is expiry day).
     - Scans option chain candidate strikes around ATM via Kite LTP batch API.
     - Picks the strike whose live market price (LTP) is closest to target premium.
  3. Fallback / Offline Mode:
     - Analytical Black-Scholes delta strike (or ATM +/- 1% of spot), rounded to nearest 50.
"""

from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING, Any

from src.greeks import DEFAULT_RISK_FREE_RATE, bs_delta, bs_price, calculate_greeks
from src.market_calendar import nifty_expiry_weekday, shift_to_previous_trading_day
from src.underlyings import Underlying, get_underlying

if TYPE_CHECKING:
    from kiteconnect import KiteConnect

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

logger = logging.getLogger(__name__)


# ======================================================================
# Expiry helpers
# ======================================================================

def get_expiry_date(
    as_of: datetime.date | None = None,
    roll_if_today: bool = True,
) -> datetime.date:
    """
    Return the nearest NIFTY weekly expiry on or after ``as_of``.

    Offline estimate only. Live trading takes expiries from the Kite NFO
    instrument list (``StrikeSelector.get_target_expiry``); use that when a
    Kite session is available.

    Parameters
    ----------
    as_of : datetime.date | None
        Reference date (defaults to today in IST). Pass the candle date in
        backtests so historical Thursday expiries are respected.
    roll_if_today : bool
        If True and ``as_of`` is itself an expiry day, return the following
        week's expiry instead.
    """
    today = as_of or datetime.datetime.now(IST).date()

    # Walk forward day by day: a day is a scheduled expiry when its weekday
    # matches the rule in force on that day (handles the cutover week).
    scheduled = today
    while True:
        if scheduled.weekday() == nifty_expiry_weekday(scheduled):
            actual = shift_to_previous_trading_day(scheduled)
            if actual > today or (actual == today and not roll_if_today):
                return actual
            if actual == today:
                logger.info("Today is NIFTY weekly expiry. Rolling to next-week contract.")
        scheduled += datetime.timedelta(days=1)


def get_expiry(
    roll_if_today: bool = True,
    as_of: datetime.date | None = None,
) -> str:
    """
    Return the nearest NIFTY weekly expiry as a 'DDMMMYY' string
    (e.g. '02SEP25'). See ``get_expiry_date`` for the rules.
    """
    return get_expiry_date(as_of=as_of, roll_if_today=roll_if_today).strftime("%d%b%y").upper()


def nearest_strike(value: float, step: int = 50) -> int:
    """Round ``value`` to the nearest multiple of ``step``."""
    return round(value / step) * step


class StrikeSelectionError(RuntimeError):
    """No tradable contract could be chosen from live data (non-NIFTY underlyings never fall back to NIFTY symbols)."""


# ======================================================================
# Strike Selector Class (Live + Cached)
# ======================================================================

class StrikeSelector:
    """
    Intelligent Strike Selector using Zerodha Kite Connect live option chain quotes.

    ``underlying`` picks the option exchange and contract name (NIFTY/NFO by default,
    SENSEX/BFO for Strategy #7). The offline fallbacks only exist for NIFTY; for any
    other underlying a missing live quote raises ``StrikeSelectionError`` instead.
    """

    def __init__(self, kite: KiteConnect | None = None, underlying: str | Underlying = "NIFTY") -> None:
        self._kite = kite
        self._ul = underlying if isinstance(underlying, Underlying) else get_underlying(underlying)
        self._cached_instruments: list[dict[str, Any]] | None = None
        self._cache_date: datetime.date | None = None
        self._last_selected_expiry: datetime.date | None = None
        self._last_rolled: bool = False

    def set_kite(self, kite: KiteConnect) -> None:
        self._kite = kite

    @property
    def last_selected_expiry(self) -> datetime.date | None:
        """The expiry date chosen in the most recent target expiry evaluation."""
        return self._last_selected_expiry

    @property
    def last_rolled(self) -> bool:
        """Whether the last expiry was rolled over because today was expiry day."""
        return self._last_rolled

    def get_instruments(self) -> list[dict[str, Any]]:
        """Fetch and cache this underlying's option instruments for the current day."""
        today = datetime.date.today()
        if self._cached_instruments is not None and self._cache_date == today:
            return self._cached_instruments

        if not self._kite:
            return []

        try:
            logger.info("Fetching %s instruments master from Kite...", self._ul.exchange)
            all_instruments = self._kite.instruments(self._ul.exchange)
            nifty_options = [
                inst for inst in all_instruments
                if inst.get("name") == self._ul.name and inst.get("instrument_type") in ("CE", "PE")
            ]
            self._cached_instruments = nifty_options
            self._cache_date = today
            logger.info("Cached %d %s option instruments for %s", len(nifty_options), self._ul.name, today)
            return self._cached_instruments
        except Exception as exc:
            logger.warning("Failed to fetch Kite instruments: %s", exc)
            return []

    def get_instrument(self, symbol: str) -> dict[str, Any] | None:
        """Find cached instrument by tradingsymbol."""
        instruments = self.get_instruments()
        for inst in instruments:
            if inst.get("tradingsymbol") == symbol:
                return inst
        return None

    def get_target_expiry(
        self,
        current_date: datetime.date | None = None,
        roll_if_today: bool = True,
    ) -> datetime.date | None:
        """Find the target weekly expiry date from active Kite instruments."""
        instruments = self.get_instruments()
        today = current_date or datetime.date.today()

        valid_expiries = sorted(list(set(
            inst["expiry"] for inst in instruments
            if inst.get("expiry") and inst["expiry"] >= today
        )))

        if not valid_expiries:
            self._last_selected_expiry = None
            self._last_rolled = False
            return None

        earliest = valid_expiries[0]
        if earliest == today and roll_if_today and len(valid_expiries) > 1:
            logger.info("Today is expiry day (%s). Rolling to next expiry (%s).", earliest, valid_expiries[1])
            self._last_rolled = True
            self._last_selected_expiry = valid_expiries[1]
            return valid_expiries[1]

        self._last_rolled = False
        self._last_selected_expiry = earliest
        return earliest

    def _fetch_candidate_ltps(
        self,
        spot: float,
        option_type: str,
        strike_range: float = 1500.0,
        current_date: datetime.date | None = None,
        roll_if_today: bool = True,
    ) -> tuple[datetime.date | None, dict[str, dict[str, Any]], dict[str, Any]]:
        """Fetch target expiry, candidate instrument map, and live Kite LTPs."""
        instruments = self.get_instruments()
        target_expiry = self.get_target_expiry(current_date=current_date, roll_if_today=roll_if_today)

        if not instruments or not target_expiry or not self._kite:
            return target_expiry, {}, {}

        candidates = [
            inst for inst in instruments
            if inst.get("expiry") == target_expiry
            and inst.get("instrument_type") == option_type
            and abs(float(inst.get("strike", 0.0)) - spot) <= strike_range
        ]
        if not candidates:
            return target_expiry, {}, {}

        sym_map = {f"{self._ul.exchange}:{c['tradingsymbol']}": c for c in candidates}
        try:
            ltp_data = self._kite.ltp(list(sym_map.keys()))
        except Exception as exc:
            logger.warning("Failed to fetch LTP for strike selection: %s", exc)
            return target_expiry, {}, {}

        return target_expiry, sym_map, ltp_data

    def select_by_premium(
        self,
        spot: float,
        option_type: str,
        current_date: datetime.date | None = None,
        roll_if_today: bool = True,
        target_premium: float | None = None,
    ) -> tuple[str, float]:
        """
        Scans candidate option contracts and picks the one with LTP closest to
        ``target_premium`` (absolute rupees), or to 1% of spot when it is not given.

        Returns
        -------
        tuple[str, float]
            (tradingsymbol, ltp)
        """
        option_type = option_type.upper()
        if option_type not in ("CE", "PE"):
            raise ValueError(f"option_type must be 'CE' or 'PE', got '{option_type}'")

        absolute = target_premium is not None
        target_premium = round(float(target_premium), 2) if absolute else round(spot * 0.01, 2)
        # An absolute target can sit far from ATM (deep ITM on expiry day), so scan wider.
        _, sym_map, ltp_data = self._fetch_candidate_ltps(
            spot, option_type, strike_range=max(1200.0, spot * 0.05) if absolute else 1200.0,
            current_date=current_date, roll_if_today=roll_if_today,
        )
        if not ltp_data:
            if self._ul.name != "NIFTY":
                raise StrikeSelectionError(f"No live {self._ul.name} {option_type} quotes for strike selection")
            fallback_sym = select_strike_fallback(spot, option_type)
            return fallback_sym, target_premium

        best_symbol = None
        best_diff = float("inf")
        best_ltp = target_premium
        best_strike = 0.0

        for key, data in ltp_data.items():
            inst = sym_map.get(key)
            if inst is None:
                continue
            ltp = float(data.get("last_price", 0.0))
            if ltp <= 0:
                continue
            diff = abs(ltp - target_premium)
            if diff < best_diff:
                best_diff = diff
                best_symbol = inst["tradingsymbol"]
                best_ltp = ltp
                best_strike = float(inst["strike"])

        if best_symbol and absolute and best_diff > 0.25 * target_premium:
            raise StrikeSelectionError(
                f"Nearest {self._ul.name} {option_type} to Rs{target_premium:.0f} is {best_symbol} at Rs{best_ltp:.2f} (more than 25% off)"
            )
        if best_symbol:
            logger.info(
                "Premium-based strike selected: spot=%.1f  target_prem=%.2f  "
                "symbol=%s  strike=%.0f  LTP=%.2f  (diff=%.2f)",
                spot, target_premium, best_symbol, best_strike, best_ltp, best_diff,
            )
            return best_symbol, best_ltp

        if self._ul.name != "NIFTY":
            raise StrikeSelectionError(f"No priced {self._ul.name} {option_type} contract found")
        fallback_sym = select_strike_fallback(spot, option_type)
        return fallback_sym, target_premium

    def select_by_delta(
        self,
        spot: float,
        option_type: str,
        target_delta: float = 0.65,
        current_date: datetime.date | None = None,
        now_dt: datetime.datetime | None = None,
        roll_if_today: bool = True,
    ) -> tuple[str, float]:
        """
        Scans candidate option contracts, computes Black-Scholes Delta from live LTP,
        and picks the contract whose |Delta| is closest to ``target_delta``.

        Returns
        -------
        tuple[str, float]
            (tradingsymbol, ltp)
        """
        option_type = option_type.upper()
        if option_type not in ("CE", "PE"):
            raise ValueError(f"option_type must be 'CE' or 'PE', got '{option_type}'")

        # NIFTY keeps its fixed 1,500-point scan; a higher-priced index (SENSEX) scans 5% of spot each way.
        target_expiry, sym_map, ltp_data = self._fetch_candidate_ltps(
            spot, option_type, strike_range=1500.0 if self._ul.name == "NIFTY" else max(1500.0, spot * 0.05),
            current_date=current_date, roll_if_today=roll_if_today,
        )
        if not ltp_data or not target_expiry:
            if self._ul.name != "NIFTY":
                raise StrikeSelectionError(f"No live {self._ul.name} {option_type} quotes for strike selection")
            return select_strike_by_delta_fallback(spot, option_type, target_delta=target_delta)

        eval_dt = now_dt or datetime.datetime.now(tz=IST)
        if eval_dt.tzinfo is None:
            eval_dt = eval_dt.replace(tzinfo=IST)

        best_symbol = None
        best_diff = float("inf")
        best_ltp = 0.0
        best_strike = 0.0
        best_delta = 0.0
        best_iv = 0.0

        for key, data in ltp_data.items():
            inst = sym_map.get(key)
            if inst is None:
                continue
            ltp = float(data.get("last_price", 0.0))
            if ltp <= 0:
                continue
            strike = float(inst["strike"])
            symbol = inst["tradingsymbol"]
            greeks = calculate_greeks(
                symbol=symbol,
                spot=spot,
                strike=strike,
                option_type=option_type,
                premium=ltp,
                candle_time=eval_dt,
                expiry_date=target_expiry,
            )
            diff = abs(abs(greeks.delta) - target_delta)
            if diff < best_diff:
                best_diff = diff
                best_symbol = symbol
                best_ltp = ltp
                best_strike = strike
                best_delta = greeks.delta
                best_iv = greeks.iv

        if best_symbol and self._ul.name != "NIFTY" and best_diff > 0.15:
            raise StrikeSelectionError(
                f"Nearest {self._ul.name} {option_type} to delta {target_delta:.2f} is {best_symbol} at delta {best_delta:+.2f} (more than 0.15 off)"
            )
        if best_symbol:
            logger.info(
                "Delta-based strike selected: spot=%.1f  target_delta=%.2f  "
                "symbol=%s  strike=%.0f  LTP=%.2f  delta=%+.3f  IV=%.1f%%",
                spot, target_delta, best_symbol, best_strike, best_ltp, best_delta, best_iv,
            )
            return best_symbol, best_ltp

        if self._ul.name != "NIFTY":
            raise StrikeSelectionError(f"No priced {self._ul.name} {option_type} contract found")
        return select_strike_by_delta_fallback(spot, option_type, target_delta=target_delta)

    def select(
        self,
        spot: float,
        option_type: str,
        mode: str = "DELTA",
        target_delta: float = 0.65,
        current_date: datetime.date | None = None,
        now_dt: datetime.datetime | None = None,
        roll_if_today: bool = True,
        target_premium: float | None = None,
    ) -> tuple[str, float]:
        """Dispatch strike selection according to configured mode ('DELTA' or 'PREMIUM')."""
        if mode.strip().upper() == "PREMIUM":
            return self.select_by_premium(
                spot, option_type, current_date=current_date, roll_if_today=roll_if_today,
                target_premium=target_premium,
            )
        return self.select_by_delta(
            spot,
            option_type,
            target_delta=target_delta,
            current_date=current_date,
            now_dt=now_dt,
            roll_if_today=roll_if_today,
        )


def select_strike_by_delta_fallback(
    spot: float,
    option_type: str,
    target_delta: float = 0.65,
    iv: float = 0.14,
    as_of: datetime.date | None = None,
) -> tuple[str, float]:
    """
    Offline analytical Black-Scholes delta fallback strike selector.

    ``as_of`` is the reference date for the expiry in the returned symbol
    (defaults to today in IST). Backtests must pass the candle date.
    """
    option_type = option_type.upper()
    if option_type not in ("CE", "PE"):
        raise ValueError(f"option_type must be 'CE' or 'PE', got '{option_type}'")

    is_call = option_type == "CE"
    atm = nearest_strike(spot)
    T = 4.0 / 365.25  # ~4 days baseline weekly DTE
    best_strike = atm
    best_diff = float("inf")
    best_prem = round(spot * 0.01, 2)

    for offset in range(-1500, 1550, 50):
        k = atm + offset
        d = abs(bs_delta(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, is_call))
        diff = abs(d - target_delta)
        if diff < best_diff:
            best_diff = diff
            best_strike = k
            best_prem = round(max(0.05, bs_price(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, is_call)), 2)

    expiry = get_expiry(roll_if_today=True, as_of=as_of)
    return f"NIFTY{expiry}{best_strike}{option_type}", best_prem


def select_strike_fallback(
    spot: float,
    option_type: str,
    as_of: datetime.date | None = None,
) -> str:
    """Offline analytical fallback strike formula (``as_of``: expiry reference date, default today)."""
    option_type = option_type.upper()
    if option_type not in ("CE", "PE"):
        raise ValueError(f"option_type must be 'CE' or 'PE', got '{option_type}'")

    atm = nearest_strike(spot)
    offset = nearest_strike(spot * 0.01)

    strike = (atm + offset) if option_type == "CE" else (atm - offset)
    expiry = get_expiry(roll_if_today=True, as_of=as_of)
    symbol = f"NIFTY{expiry}{strike}{option_type}"
    return symbol


# Global default selector instance
_default_selector = StrikeSelector()


def select_strike(
    spot: float,
    option_type: str,
    kite: KiteConnect | None = None,
) -> str:
    """
    Main strike selector function.
    Uses live LTP scan if kite is provided; otherwise uses fallback formula.
    """
    if kite:
        _default_selector.set_kite(kite)
        symbol, _ = _default_selector.select_by_premium(spot, option_type)
        return symbol
    return select_strike_fallback(spot, option_type)
