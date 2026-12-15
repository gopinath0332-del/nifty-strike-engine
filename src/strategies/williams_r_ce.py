"""
src/strategies/williams_r_ce.py
===============================
Strategy #2: Williams %R CE-Only Breakout Strategy (WILLIAMS_R_CE_V1).

Entry (CE only):
  - bull_trend == True (Supertrend 10, 2.0)
  - rsi(14) > 70
  - close > Traditional Pivot R1
  - close > Bollinger Band upper (length=15, mult=3.0)
  - williams_r(14) > -30

Exits (whichever triggers first):
  1. Supertrend flip (bear_trend == True)
  2. Initial option stop-loss (-13% from entry price)
  3. Stepped trailing stop-loss (+15% option move -> +10% SL ratchet)
  4. Hard EOD exit (15:10 IST)
"""

from __future__ import annotations

import logging
from datetime import date, time
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.candle_builder import Candle
from src.indicators import apply_all
from src.signal_engine import SignalEngine, SignalResult
from src.strategies.base import BaseStrategy

if TYPE_CHECKING:
    from config.settings import Settings, StrategyConfig

logger = logging.getLogger(__name__)


class SteppedTrailingStop:
    """
    Entry-price-referenced stepped percentage trailing stop-loss.

    Parameters
    ----------
    initial_sl_pct   : Initial stop-loss fraction below entry (e.g. 0.13 for -13%).
    step_trigger_pct : Profit move fraction per step (e.g. 0.15 for +15%).
    step_move_pct    : Stop-loss advance fraction per step (e.g. 0.10 for +10%).
    """

    def __init__(
        self,
        initial_sl_pct: float = 0.13,
        step_trigger_pct: float = 0.15,
        step_move_pct: float = 0.10,
    ) -> None:
        self.initial_sl_pct = initial_sl_pct
        self.step_trigger_pct = step_trigger_pct
        self.step_move_pct = step_move_pct

        self._entry_price: float | None = None
        self._highest_price: float | None = None
        self._sl_price: float | None = None
        self._current_step: int = 0

    @property
    def is_active(self) -> bool:
        return self._entry_price is not None and self._sl_price is not None

    @property
    def entry_price(self) -> float | None:
        return self._entry_price

    @property
    def highest_price(self) -> float | None:
        return self._highest_price

    @property
    def sl_price(self) -> float | None:
        return self._sl_price

    @property
    def current_step(self) -> int:
        return self._current_step

    def reset(self, entry_price: float, highest_price: float | None = None) -> None:
        """Initialize or restore trailing stop state for an open option position."""
        if entry_price <= 0:
            self.clear()
            return
        self._entry_price = float(entry_price)
        self._highest_price = max(self._entry_price, float(highest_price or entry_price))
        self._current_step = 0
        self._sl_price = self._entry_price * (1.0 - self.initial_sl_pct)
        self._recompute_step()

    def clear(self) -> None:
        """Clear trailing stop state when position closes."""
        self._entry_price = None
        self._highest_price = None
        self._sl_price = None
        self._current_step = 0

    def _recompute_step(self) -> None:
        if self._entry_price is None or self._highest_price is None:
            return
        gain_pct = (self._highest_price - self._entry_price) / self._entry_price
        if gain_pct > 0 and self.step_trigger_pct > 0:
            step = int((gain_pct + 1e-9) // self.step_trigger_pct)
        else:
            step = 0
        if step > self._current_step:
            self._current_step = step
            new_sl = self._entry_price * (1.0 - self.initial_sl_pct + self.step_move_pct * step)
            if self._sl_price is None or new_sl > self._sl_price:
                self._sl_price = new_sl
                logger.info(
                    "Trailing SL ratcheted to step %d: SL=%.2f (%.1f%% vs entry %.2f, high=%.2f)",
                    self._current_step,
                    self._sl_price,
                    ((self._sl_price / self._entry_price) - 1.0) * 100.0,
                    self._entry_price,
                    self._highest_price,
                )

    def update_and_check(self, ltp: float) -> tuple[bool, str]:
        """
        Update highest observed option price and check if stop-loss is breached.
        Returns ``(triggered, reason)``.
        """
        if not self.is_active or ltp <= 0 or self._entry_price is None or self._sl_price is None:
            return False, ""

        if self._highest_price is None or ltp > self._highest_price:
            self._highest_price = float(ltp)
            self._recompute_step()

        if ltp <= self._sl_price:
            if self._current_step == 0:
                reason = f"Stop Loss (-{self.initial_sl_pct * 100:.0f}%)"
            else:
                locked_pct = ((self._sl_price / self._entry_price) - 1.0) * 100.0
                reason = f"Trailing SL ({locked_pct:+.1f}%)"
            return True, reason

        return False, ""


class WilliamsRCEStrategy(BaseStrategy):
    """Strategy #2 — Williams %R CE-Only Breakout (WILLIAMS_R_CE_V1)."""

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
        params = config.params or {}
        self.williams_r_length = int(params.get("williams_r_length", 14))
        self.williams_r_threshold = float(params.get("williams_r_threshold", -30.0))
        self.trailing_stop = SteppedTrailingStop(
            initial_sl_pct=float(params.get("initial_sl_pct", 0.13)),
            step_trigger_pct=float(params.get("tsl_trigger_pct", 0.15)),
            step_move_pct=float(params.get("tsl_move_pct", 0.10)),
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
        params = self.config.params or {}
        st_atr = int(params.get("st_atr_period", s.st_atr_period if s else 10))
        st_fac = float(params.get("st_factor", s.st_factor if s else 2.0))
        st_buf = float(params.get("st_buffer_points", s.st_buffer_points if s else 0.0))
        rsi_len = int(params.get("rsi_length", s.rsi_length if s else 14))
        bb_len = int(params.get("bb_length", 15))
        bb_mult = float(params.get("bb_mult", 3.0))

        annotated = apply_all(
            df,
            st_atr_period=st_atr,
            st_factor=st_fac,
            st_buffer_points=st_buf,
            rsi_length=rsi_len,
            bb_length=bb_len,
            bb_mult=bb_mult,
            williams_r_length=self.williams_r_length,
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
            "s1": float(last["s1"]) if pd.notna(last.get("s1")) else None,
            "williams_r": float(last["williams_r"]) if pd.notna(last.get("williams_r")) else None,
        }
        return annotated, indicators

    def evaluate(self, candle: Candle, indicators: dict[str, Any]) -> SignalResult:
        result = self._engine.evaluate(candle, indicators)

        # CE-only strategy: never enter PE
        if result.pe_entry:
            result.pe_entry = False

        # Additional Williams %R > -30 filter for CE entry
        if result.ce_entry:
            wr_val = indicators.get("williams_r")
            if wr_val is None or wr_val <= self.williams_r_threshold:
                result.ce_entry = False

        # Format EOD reason with configured exit time
        if (result.exit_ce or result.exit_pe) and result.exit_reason.startswith("EOD"):
            result.exit_reason = f"EOD {self.config.eod_exit_time} Exit"

        return result

    def on_entry_filled(self, option_type: str, entry_price: float | None = None) -> None:
        self._engine.on_entry_filled(option_type)
        if entry_price is not None and entry_price > 0:
            self.trailing_stop.reset(entry_price)

    def on_exit_filled(self) -> None:
        self._engine.on_exit_filled()
        self.trailing_stop.clear()

    def restore_state(
        self,
        position: str | None,
        trade_today: int,
        last_reset_date: date | None = None,
        entry_price: float | None = None,
        highest_price: float | None = None,
    ) -> None:
        self._engine.restore_state(
            position=position,
            trade_today=trade_today,
            last_reset_date=last_reset_date,
        )
        if position and entry_price is not None and entry_price > 0:
            self.trailing_stop.reset(entry_price, highest_price=highest_price)
        else:
            self.trailing_stop.clear()

    def on_option_tick(self, ltp: float) -> tuple[bool, str]:
        if self.position is None:
            return False, ""
        return self.trailing_stop.update_and_check(ltp)
