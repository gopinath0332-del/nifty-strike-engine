"""
src/strategies/momentum_breakout_ce.py
======================================
Strategy #4: Momentum Breakout CE (MOMENTUM_BREAKOUT_CE_V1).
Also runs Strategy #7: Sensex CE (SENSEX_CE_V1) with ``params.cpr_wide_threshold``.
Also runs Strategy #8: Sensex Narrow-CPR CE (SENSEX_NARROW_CPR_CE_V1) with
``params.cpr_narrow_threshold``, ``params.rsi_max`` and ``params.williams_r_length`` /
``params.williams_r_threshold``.
Also runs Strategy #5: Gap Up Call (GAP_UP_CALL_V1), 5m, with
``params.require_green_candle: true`` (entry also needs close > open)
and an option stop-loss / stepped TSL when ``params.initial_sl_pct`` is set.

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

from datetime import date, time
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.candle_builder import Candle
from src.indicators import williams_r
from src.signal_engine import IST, SignalResult
from src.strategies.base_v9 import BaseV9Strategy
from src.strategies.williams_r_ce import SteppedTrailingStop

if TYPE_CHECKING:
    from config.settings import Settings, StrategyConfig


class MomentumBreakoutCEStrategy(BaseV9Strategy):
    """Strategy #4 — V9 breakout rules, CE leg only, entries from 09:30."""

    def __init__(
        self,
        config: StrategyConfig,
        settings: Settings | None = None,
        state_manager: Any = None,
    ) -> None:
        super().__init__(config=config, settings=settings, state_manager=state_manager)
        p = config.params or {}
        # None = no option-level stop; live and backtest only check SL/TSL when this is set.
        self.trailing_stop: SteppedTrailingStop | None = None
        if p.get("initial_sl_pct") is not None:
            self.trailing_stop = SteppedTrailingStop(
                initial_sl_pct=float(p["initial_sl_pct"]),
                step_trigger_pct=float(p.get("tsl_trigger_pct", 0.0)),  # 0 = fixed SL, no trailing
                step_move_pct=float(p.get("tsl_move_pct", 0.0)),
            )

    def compute_indicators(
        self,
        df: pd.DataFrame,
        daily_pivots: dict[str, float] | None = None,
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        annotated, indicators = super().compute_indicators(df, daily_pivots)
        wr_len = self.config.params.get("williams_r_length")
        if wr_len is not None:  # Strategy #8 only
            annotated = williams_r(annotated, int(wr_len))
            last = annotated["williams_r"].iloc[-1]
            indicators["williams_r"] = float(last) if pd.notna(last) else None
        return annotated, indicators

    def evaluate(self, candle: Candle, indicators: dict[str, Any]) -> SignalResult:
        result = self._engine.evaluate(candle, indicators)
        result.pe_entry = False  # CE-only

        # Candle timestamps are open times: first eligible candle is the one opening at entry_start_time.
        start = time.fromisoformat(str(self.config.params.get("entry_start_time", "09:15")))
        if candle.timestamp.astimezone(IST).time() < start:
            result.ce_entry = False
        if self.config.params.get("require_green_candle", False) and candle.close <= candle.open:
            result.ce_entry = False
        # Strategy #7: block entry on a wide CPR (width % of pivot >= threshold); unknown width also blocks.
        wide_at = self.config.params.get("cpr_wide_threshold")
        if wide_at is not None:
            width = indicators.get("cpr_width_pct")
            if width is None or width >= float(wide_at):
                result.ce_entry = False
        # Strategy #8 filters; an unknown indicator value blocks entry.
        p = self.config.params
        if p.get("cpr_narrow_threshold") is not None:
            width = indicators.get("cpr_width_pct")
            if width is None or width > float(p["cpr_narrow_threshold"]):  # narrow = width <= threshold
                result.ce_entry = False
        if p.get("rsi_max") is not None:
            rsi_val = indicators.get("rsi")
            if rsi_val is None or rsi_val >= float(p["rsi_max"]):
                result.ce_entry = False
        if p.get("williams_r_threshold") is not None:
            wr = indicators.get("williams_r")
            if wr is None or wr <= float(p["williams_r_threshold"]):
                result.ce_entry = False

        if result.exit_reason.startswith("EOD"):
            result.exit_reason = f"EOD {self.config.eod_exit_time} Exit"
        return result

    def on_entry_filled(self, option_type: str, entry_price: float | None = None) -> None:
        super().on_entry_filled(option_type)
        if self.trailing_stop is not None and entry_price:
            self.trailing_stop.reset(entry_price)

    def on_exit_filled(self) -> None:
        super().on_exit_filled()
        if self.trailing_stop is not None:
            self.trailing_stop.clear()

    def restore_state(
        self,
        position: str | None,
        trade_today: int,
        last_reset_date: date | None = None,
        entry_price: float | None = None,
        highest_price: float | None = None,
    ) -> None:
        super().restore_state(position, trade_today, last_reset_date)
        if self.trailing_stop is not None:
            if position and entry_price:
                self.trailing_stop.reset(entry_price, highest_price=highest_price)
            else:
                self.trailing_stop.clear()

    def on_option_tick(self, ltp: float) -> tuple[bool, str]:
        if self.trailing_stop is None or self.position is None:
            return False, ""
        return self.trailing_stop.update_and_check(ltp)
