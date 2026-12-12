"""
src/strategies/base.py
======================
Abstract base class for all NIFTY options strategies in the portfolio.

Each strategy owns its own SignalEngine (or equivalent state machine),
timeframe_minutes, and indicator calculation hook, while sharing the
portfolio's market data feed, broker connection, and capital pool.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.candle_builder import Candle
from src.signal_engine import SignalResult

if TYPE_CHECKING:
    from config.settings import Settings, StrategyConfig


class BaseStrategy(ABC):
    """Abstract interface for a portfolio strategy."""

    def __init__(self, config: StrategyConfig, settings: Settings | None = None) -> None:
        self.config = config
        self.settings = settings

    def _param_or_setting(self, key: str, default: float) -> float:
        """Resolve a numeric tunable: ``config.params[key]`` overrides the
        global ``Settings.<key>``; ``default`` is used only when no Settings
        object was supplied (e.g. bare unit tests)."""
        params = self.config.params or {}
        if key in params:
            return float(params[key])
        if self.settings is not None:
            return float(getattr(self.settings, key))
        return float(default)

    @property
    def strategy_id(self) -> str:
        return self.config.id

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def label(self) -> str:
        return self.config.label or self.config.name

    @property
    def description(self) -> str:
        return self.config.description

    @property
    def timeframe_minutes(self) -> int:
        return self.config.timeframe_minutes

    @property
    @abstractmethod
    def position(self) -> str | None:
        """Currently held option type ('CE', 'PE', or None)."""

    @property
    @abstractmethod
    def trade_today(self) -> int:
        """Number of trades taken today by this strategy."""

    @property
    @abstractmethod
    def signal_engine(self) -> Any:
        """Underlying signal engine for OrderManager / StateManager integration."""

    @abstractmethod
    def compute_indicators(
        self,
        df: pd.DataFrame,
        daily_pivots: dict[str, float] | None = None,
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        """
        Compute technical indicators on ``df`` and return
        ``(annotated_df, latest_indicators_dict)``.
        """

    @abstractmethod
    def evaluate(self, candle: Candle, indicators: dict[str, Any]) -> SignalResult:
        """Evaluate entry/exit rules on a closed candle."""

    @abstractmethod
    def on_entry_filled(self, option_type: str) -> None:
        """Notify strategy that an entry order was filled."""

    @abstractmethod
    def on_exit_filled(self) -> None:
        """Notify strategy that an exit order was filled."""

    @abstractmethod
    def restore_state(
        self,
        position: str | None,
        trade_today: int,
        last_reset_date: date | None = None,
    ) -> None:
        """Restore persisted state on startup/reconciliation."""

    def on_option_tick(self, ltp: float) -> tuple[bool, str]:
        """
        Evaluate option-level stop-loss / trailing stop-loss on a live option LTP tick.
        Returns ``(should_exit, reason)``. Default is a no-op ``(False, "")``.
        """
        return False, ""
