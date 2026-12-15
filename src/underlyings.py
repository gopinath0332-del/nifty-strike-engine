"""
src/underlyings.py
==================
Index underlyings the engine can trade options on. NIFTY (NSE, NFO) is the default;
SENSEX (BSE, BFO) is used by Strategy #7 (``params.underlying: SENSEX``).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Underlying:
    name: str            # instrument-master "name" and tradingsymbol prefix
    spot_token: int      # Kite instrument token of the index (feed + candles + pivots)
    ltp_key: str         # Kite quote key of the index, e.g. "NSE:NIFTY 50"
    exchange: str        # exchange of its options (NFO / BFO)
    strike_step: int
    exchange_rate: float | None  # exchange turnover charge; None = PositionSizer default (NSE)


UNDERLYINGS: dict[str, Underlying] = {
    "NIFTY": Underlying("NIFTY", 256265, "NSE:NIFTY 50", "NFO", 50, None),
    # BSE options: 0.0325% of premium turnover (Kite virtual contract note, Dec 2026)
    "SENSEX": Underlying("SENSEX", 265, "BSE:SENSEX", "BFO", 100, 0.000325),
}


def get_underlying(name: str | None) -> Underlying:
    key = (name or "NIFTY").strip().upper()
    if key not in UNDERLYINGS:
        raise ValueError(f"Unknown underlying '{name}'. Supported: {', '.join(UNDERLYINGS)}")
    return UNDERLYINGS[key]
