"""
src/strategies/overbought_zone_ce.py
====================================
Strategy #6: Overbought Zone CE (OVERBOUGHT_ZONE_CE_V1), CE only (timeframe from config).

V9 breakout rules (Supertrend, RSI, daily Traditional Pivot R1, Bollinger upper
band) plus two extra momentum filters, all read from ``params``:
  - CCI(cci_length) > cci_threshold
  - Williams %R(williams_r_length) > williams_r_threshold

Exit: Supertrend flip (close below Supertrend), else hard EOD exit.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from src.candle_builder import Candle
from src.indicators import cci, williams_r
from src.signal_engine import SignalResult
from src.strategies.momentum_breakout_ce import MomentumBreakoutCEStrategy


class OverboughtZoneCEStrategy(MomentumBreakoutCEStrategy):
    """Strategy #6 — V9 CE rules + CCI and Williams %R overbought filters."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        p = self.config.params
        self.cci_length = int(p.get("cci_length", 20))
        self.cci_threshold = float(p.get("cci_threshold", 280.0))
        self.williams_r_length = int(p.get("williams_r_length", 14))
        self.williams_r_threshold = float(p.get("williams_r_threshold", -15.0))

    def compute_indicators(
        self,
        df: pd.DataFrame,
        daily_pivots: dict[str, float] | None = None,
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        annotated, indicators = super().compute_indicators(df, daily_pivots)
        annotated = williams_r(cci(annotated, self.cci_length), self.williams_r_length)
        last = annotated.iloc[-1]
        for key in ("cci", "williams_r"):
            indicators[key] = float(last[key]) if pd.notna(last[key]) else None
        return annotated, indicators

    def evaluate(self, candle: Candle, indicators: dict[str, Any]) -> SignalResult:
        result = super().evaluate(candle, indicators)
        if result.ce_entry:
            cci_val, wr_val = indicators.get("cci"), indicators.get("williams_r")
            if (
                cci_val is None
                or wr_val is None
                or cci_val <= self.cci_threshold
                or wr_val <= self.williams_r_threshold
            ):
                result.ce_entry = False
        return result
