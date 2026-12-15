"""
src/strategies/registry.py
==========================
Registry and factory for portfolio strategies.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable

from src.strategies.advanced_pe import AdvancedPEStrategy
from src.strategies.base import BaseStrategy
from src.strategies.base_v9 import BaseV9Strategy
from src.strategies.momentum_breakout_ce import MomentumBreakoutCEStrategy
from src.strategies.overbought_zone_ce import OverboughtZoneCEStrategy
from src.strategies.williams_r_ce import WilliamsRCEStrategy

if TYPE_CHECKING:
    from config.settings import Settings, StrategyConfig

logger = logging.getLogger(__name__)

_STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {
    "strategy_1": BaseV9Strategy,
    "NIFTY_OPTIONS_BUY_V9": BaseV9Strategy,
    "strategy_2": WilliamsRCEStrategy,
    "WILLIAMS_R_CE_V1": WilliamsRCEStrategy,
    "strategy_3": AdvancedPEStrategy,
    "ADVANCED_PE_V1": AdvancedPEStrategy,
    "strategy_4": MomentumBreakoutCEStrategy,
    "MOMENTUM_BREAKOUT_CE_V1": MomentumBreakoutCEStrategy,
    "strategy_5": MomentumBreakoutCEStrategy,
    "GAP_UP_CALL_V1": MomentumBreakoutCEStrategy,
    "strategy_7": MomentumBreakoutCEStrategy,
    "SENSEX_CE_V1": MomentumBreakoutCEStrategy,
    "strategy_8": MomentumBreakoutCEStrategy,
    "SENSEX_NARROW_CPR_CE_V1": MomentumBreakoutCEStrategy,
    "strategy_6": OverboughtZoneCEStrategy,
    "OVERBOUGHT_ZONE_CE_V1": OverboughtZoneCEStrategy,
}


def register_strategy(key: str, strategy_cls: type[BaseStrategy]) -> None:
    """Register a strategy class by id or strategy name."""
    _STRATEGY_REGISTRY[key] = strategy_cls


def create_strategy(
    config: StrategyConfig,
    settings: Settings | None = None,
    state_manager: Any = None,
) -> BaseStrategy:
    """Instantiate a strategy from its StrategyConfig."""
    cls = _STRATEGY_REGISTRY.get(config.id) or _STRATEGY_REGISTRY.get(config.name)
    if cls is None:
        raise ValueError(
            f"Unknown strategy '{config.id}' / '{config.name}'. "
            f"Registered keys: {sorted(_STRATEGY_REGISTRY.keys())}"
        )
    return cls(config=config, settings=settings, state_manager=state_manager)


def build_portfolio(
    settings: Settings,
    state_manager_factory: Callable[[StrategyConfig], Any] | None = None,
) -> list[BaseStrategy]:
    """Instantiate all enabled strategies from settings.portfolio_strategies."""
    strategies: list[BaseStrategy] = []
    for cfg in settings.portfolio_strategies:
        if not cfg.enabled:
            logger.info("Strategy '%s' (%s) is disabled in settings — skipping.", cfg.id, cfg.name)
            continue
        sm = state_manager_factory(cfg) if state_manager_factory else None
        strat = create_strategy(cfg, settings=settings, state_manager=sm)
        strategies.append(strat)
        logger.info(
            "Loaded portfolio strategy: %s (%s) | TF=%dm | Delta=%.2f",
            strat.strategy_id,
            strat.name,
            strat.timeframe_minutes,
            cfg.target_delta,
        )
    return strategies
