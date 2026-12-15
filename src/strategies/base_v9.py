"""
src/strategies/base_v9.py
=========================
Strategy #1: Base CE/PE Breakout Strategy (NIFTY_OPTIONS_BUY_V9).

Wraps SignalEngine and src/indicators.apply_all() so the existing
Supertrend + RSI + Bollinger Bands + Pivot R1/S1 strategy runs cleanly
as Strategy #1 inside the multi-strategy portfolio.
"""

from __future__ import annotations

from datetime import date, time
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.candle_builder import Candle
from src.indicators import apply_all
from src.signal_engine import SignalEngine, SignalResult
from src.strategies.base import BaseStrategy

if TYPE_CHECKING:
    from config.settings import Settings, StrategyConfig


class BaseV9Strategy(BaseStrategy):
    """Strategy #1 — Base CE/PE Breakout (NIFTY_OPTIONS_BUY_V9)."""

    def __init__(
        self,
        config: StrategyConfig,
        settings: Settings | None = None,
        state_manager: Any = None,
    ) -> None:
        super().__init__(config=config, settings=settings)
        self._engine = SignalEngine(
            entry_cutoff=time(*config.entry_cutoff_hhmm),
            eod_exit=time(*config.eod_exit_hhmm),
            state_manager=state_manager,
            skip_first_candle=config.skip_first_candle,
            rsi_overbought=self._param_or_setting("rsi_overbought", 70.0),
            rsi_oversold=self._param_or_setting("rsi_oversold", 30.0),
            max_trades_per_day=config.max_trades_per_day,
        )

    @property
    def position(self) -> str | None:
        return self._engine.position

    @property
    def trade_today(self) -> int:
        return self._engine.trade_today

    @property
    def signal_engine(self) -> SignalEngine:
        return self._engine

    def compute_indicators(
        self,
        df: pd.DataFrame,
        daily_pivots: dict[str, float] | None = None,
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        s = self.settings
        st_atr = int(self.config.params.get("st_atr_period", s.st_atr_period if s else 10))
        st_fac = float(self.config.params.get("st_factor", s.st_factor if s else 3.0))
        st_buf = float(self.config.params.get("st_buffer_points", s.st_buffer_points if s else 0.0))
        rsi_len = int(self.config.params.get("rsi_length", s.rsi_length if s else 14))
        bb_len = int(self.config.params.get("bb_length", s.bb_length if s else 20))
        bb_mult = float(self.config.params.get("bb_mult", s.bb_mult if s else 2.0))

        annotated = apply_all(
            df,
            st_atr_period=st_atr,
            st_factor=st_fac,
            st_buffer_points=st_buf,
            rsi_length=rsi_len,
            bb_length=bb_len,
            bb_mult=bb_mult,
            daily_pivots=daily_pivots,
        )

        last = annotated.iloc[-1]
        indicators = {
            "bull_trend": bool(last.get("bull_trend", False)),
            "bear_trend": bool(last.get("bear_trend", False)),
            "rsi": float(last["rsi"]) if pd.notna(last.get("rsi")) else None,
            "upper_bb": float(last["bb_upper"]) if pd.notna(last.get("bb_upper")) else None,
            "lower_bb": float(last["bb_lower"]) if pd.notna(last.get("bb_lower")) else None,
            "r1": float(last["r1"]) if pd.notna(last.get("r1")) else None,
            "cpr_width_pct": float(last["cpr_width_pct"]) if pd.notna(last.get("cpr_width_pct")) else None,
            "s1": float(last["s1"]) if pd.notna(last.get("s1")) else None,
        }
        return annotated, indicators

    def evaluate(self, candle: Candle, indicators: dict[str, Any]) -> SignalResult:
        return self._engine.evaluate(candle, indicators)

    def on_entry_filled(self, option_type: str) -> None:
        self._engine.on_entry_filled(option_type)

    def on_exit_filled(self) -> None:
        self._engine.on_exit_filled()

    def restore_state(
        self,
        position: str | None,
        trade_today: int,
        last_reset_date: date | None = None,
    ) -> None:
        self._engine.restore_state(
            position=position,
            trade_today=trade_today,
            last_reset_date=last_reset_date,
        )
