"""
src/strategies/momentum_breakout_ce.py
======================================
Strategy #4: Momentum Breakout CE (MOMENTUM_BREAKOUT_CE_V1).

Same rules as Strategy #1 (V9), CE leg only, with its own indicator
params and trading window (all from ``config/settings.yml``):

Entry (CE only), on a closed candle that opens at/after ``entry_start_time``:
  - close > Supertrend (bull_trend)       Supertrend(10, 2.3)
  - RSI(14) > 70
  - close > daily Traditional Pivot R1
  - close > upper Bollinger Band          BB(15, 3)

Exit:
  1. Supertrend flip (bear_trend)
  2. Hard EOD exit at ``eod_exit_time`` (15:10)
"""

from __future__ import annotations

from datetime import time
from typing import Any

from src.candle_builder import Candle
from src.signal_engine import IST, SignalResult
from src.strategies.base_v9 import BaseV9Strategy


class MomentumBreakoutCEStrategy(BaseV9Strategy):
    """Strategy #4 — V9 breakout rules, CE leg only, entries from 09:30."""

    def evaluate(self, candle: Candle, indicators: dict[str, Any]) -> SignalResult:
        result = self._engine.evaluate(candle, indicators)
        result.pe_entry = False  # CE-only

        # Candle timestamps are open times: first eligible candle is the one opening at entry_start_time.
        start = time.fromisoformat(str(self.config.params.get("entry_start_time", "09:15")))
        if candle.timestamp.astimezone(IST).time() < start:
            result.ce_entry = False

        if result.exit_reason.startswith("EOD"):
            result.exit_reason = f"EOD {self.config.eod_exit_time} Exit"
        return result
