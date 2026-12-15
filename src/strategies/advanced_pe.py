"""
src/strategies/advanced_pe.py
=============================
Strategy #3: Advanced PE-Only Strategy (ADVANCED_PE_V1).

Entry (PE only, all 8 conditions on closed 3m NIFTY 50 Spot candles):
  1. close < Supertrend(10, 2.0)  (bear_trend == True)
  2. close < EMA(200)
  3. RSI(20) < 30
  4. CCI(20) < -200
  5. Williams %R(14) < -85
  6. close < Traditional Daily Pivot S1
  7. CPR is Narrow (CPR Width % <= 0.2)
  8. close < Bollinger Band Lower(20, 2.0)

Exits (whichever triggers first):
  1. RSI(20) > 45
  2. Hard EOD exit (15:20 IST)
"""

from __future__ import annotations

import logging
from datetime import date, time
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.candle_builder import Candle
from src.indicators import apply_all
from src.signal_engine import IST, SignalEngine, SignalResult
from src.strategies.base import BaseStrategy

if TYPE_CHECKING:
    from config.settings import Settings, StrategyConfig

logger = logging.getLogger(__name__)


class AdvancedPEStrategy(BaseStrategy):
    """Strategy #3 — Advanced PE-Only Strategy (ADVANCED_PE_V1)."""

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
            max_trades_per_day=config.max_trades_per_day,
        )
        params = config.params or {}
        self.st_atr_period = int(params.get("st_atr_period", 10))
        self.st_factor = float(params.get("st_factor", 2.0))
        self.st_buffer_points = float(params.get("st_buffer_points", 0.0))
        self.ema_length = int(params.get("ema_length", 200))
        self.rsi_length = int(params.get("rsi_length", 20))
        self.rsi_entry_threshold = float(params.get("rsi_entry_threshold", 30.0))
        self.rsi_exit_threshold = float(params.get("rsi_exit_threshold", 45.0))
        self.cci_length = int(params.get("cci_length", 20))
        self.cci_threshold = float(params.get("cci_threshold", -200.0))
        self.williams_r_length = int(params.get("williams_r_length", 14))
        self.williams_r_threshold = float(params.get("williams_r_threshold", -85.0))
        self.cpr_narrow_threshold = float(params.get("cpr_narrow_threshold", 0.2))
        self.bb_length = int(params.get("bb_length", 20))
        self.bb_mult = float(params.get("bb_mult", 2.0))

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
        annotated = apply_all(
            df,
            st_atr_period=self.st_atr_period,
            st_factor=self.st_factor,
            st_buffer_points=self.st_buffer_points,
            rsi_length=self.rsi_length,
            bb_length=self.bb_length,
            bb_mult=self.bb_mult,
            williams_r_length=self.williams_r_length,
            ema_length=self.ema_length,
            cci_length=self.cci_length,
            cpr_narrow_threshold=self.cpr_narrow_threshold,
            daily_pivots=daily_pivots,
        )

        last = annotated.iloc[-1]
        indicators = {
            "st": float(last["st"]) if pd.notna(last.get("st")) else None,
            "bull_trend": bool(last.get("bull_trend", False)),
            "bear_trend": bool(last.get("bear_trend", False)),
            "ema": float(last["ema"]) if pd.notna(last.get("ema")) else None,
            "rsi": float(last["rsi"]) if pd.notna(last.get("rsi")) else None,
            "cci": float(last["cci"]) if pd.notna(last.get("cci")) else None,
            "williams_r": float(last["williams_r"]) if pd.notna(last.get("williams_r")) else None,
            "upper_bb": float(last["bb_upper"]) if pd.notna(last.get("bb_upper")) else None,
            "lower_bb": float(last["bb_lower"]) if pd.notna(last.get("bb_lower")) else None,
            "r1": float(last["r1"]) if pd.notna(last.get("r1")) else None,
            "s1": float(last["s1"]) if pd.notna(last.get("s1")) else None,
            "cpr_width_pct": float(last["cpr_width_pct"]) if pd.notna(last.get("cpr_width_pct")) else None,
            "cpr_is_narrow": bool(last.get("cpr_is_narrow", False)),
        }
        return annotated, indicators

    def evaluate(self, candle: Candle, indicators: dict[str, Any]) -> SignalResult:
        result = SignalResult(
            rsi=indicators.get("rsi"),
            bull_trend=indicators.get("bull_trend", False),
            bear_trend=indicators.get("bear_trend", False),
            close=candle.close,
            r1=indicators.get("r1"),
            s1=indicators.get("s1"),
            upper_bb=indicators.get("upper_bb"),
            lower_bb=indicators.get("lower_bb"),
        )

        candle_time = candle.timestamp.astimezone(IST).time()
        candle_date = candle.timestamp.astimezone(IST).date()

        # Reset daily counters on new trading day
        self._engine._maybe_reset_daily(candle_date)

        # ---- Hard EOD Exit (highest priority) -------------------------
        if candle_time >= self._engine.eod_exit and self._engine.position is not None:
            if self._engine.position == "CE":
                result.exit_ce = True
            else:
                result.exit_pe = True
            result.exit_reason = f"EOD {self.config.eod_exit_time} Exit"
            logger.info("Strategy #3 EOD exit triggered at %s", candle_time)
            return result

        rsi_val = indicators.get("rsi")

        # ---- RSI Mean-Reversion Exit (RSI > 45) -----------------------
        if (
            self._engine.position == "PE"
            and rsi_val is not None
            and rsi_val > self.rsi_exit_threshold
        ):
            result.exit_pe = True
            result.exit_reason = f"RSI > {self.rsi_exit_threshold:g} Exit"
            logger.info(
                "Strategy #3 RSI exit triggered at %s | RSI=%.2f > %.2f",
                candle_time, rsi_val, self.rsi_exit_threshold,
            )
            return result

        # ---- Opening candle filter ------------------------------------
        if self._engine.skip_first_candle and candle_time <= time(9, 15):
            return result

        # ---- PE-Only Entry (8 conditions) -----------------------------
        if (
            candle_time >= self._engine.entry_cutoff
            or self._engine.position is not None
            or self._engine.trade_today >= self._engine.max_trades_per_day
        ):
            return result

        close = candle.close
        st_val = indicators.get("st")
        bear = bool(indicators.get("bear_trend", False))
        ema_val = indicators.get("ema")
        cci_val = indicators.get("cci")
        wr_val = indicators.get("williams_r")
        s1_val = indicators.get("s1")
        cpr_is_narrow = bool(indicators.get("cpr_is_narrow", False))
        lower_bb = indicators.get("lower_bb")

        if any(v is None for v in (st_val, ema_val, rsi_val, cci_val, wr_val, s1_val, lower_bb)):
            return result

        if (
            bear
            and close < st_val
            and close < ema_val
            and rsi_val < self.rsi_entry_threshold
            and cci_val < self.cci_threshold
            and wr_val < self.williams_r_threshold
            and close < s1_val
            and cpr_is_narrow
            and close < lower_bb
        ):
            result.pe_entry = True
            logger.info(
                "Strategy #3 PE entry at %s | close=%.2f ST=%.2f EMA=%.2f RSI=%.2f CCI=%.2f %%R=%.2f S1=%.2f BB_L=%.2f CPR_Narrow=%s",
                candle_time, close, st_val, ema_val, rsi_val, cci_val, wr_val, s1_val, lower_bb, cpr_is_narrow,
            )

        return result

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
