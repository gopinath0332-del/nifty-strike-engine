"""
config/settings.py
==================
Application Settings Loader.

Architecture:
  - Secrets & Credentials (API keys, secrets, tokens, webhook) -> .env
  - All Strategy, Trade, Timing, and Indicator settings -> config/settings.yml
    (SINGLE SOURCE OF TRUTH)
"""

from __future__ import annotations

import os
import re
from typing import Any
import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SETTINGS_YML_PATH = os.path.join(os.path.dirname(__file__), "settings.yml")
SETTINGS_YAML_PATH = os.path.join(os.path.dirname(__file__), "settings.yaml")


def _resolve_yaml_path(custom_path: str | None = None) -> str:
    """Resolves path to settings.yml (primary single source of truth)."""
    if custom_path and os.path.exists(custom_path):
        return custom_path
    if os.path.exists(SETTINGS_YML_PATH):
        return SETTINGS_YML_PATH
    if os.path.exists(SETTINGS_YAML_PATH):
        return SETTINGS_YAML_PATH
    return SETTINGS_YML_PATH


def _load_yaml_settings(yaml_path: str | None = None) -> dict:
    """
    Parses settings.yml into a dictionary.
    settings.yml is the single source of truth for all strategy parameters.
    """
    target_path = _resolve_yaml_path(yaml_path)
    if not os.path.exists(target_path):
        raise FileNotFoundError(
            f"Configuration file not found: {target_path}. "
            "config/settings.yml is required as the single source of truth."
        )

    with open(target_path, "r", encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}

    parsed = {}

    # Trade settings
    trade = doc.get("trade", {})
    if "lot_size" in trade:
        parsed["lot_size"] = int(trade["lot_size"])
    if "max_trades_per_day" in trade:
        parsed["max_trades_per_day"] = int(trade["max_trades_per_day"])
    if "product" in trade:
        parsed["product"] = str(trade["product"]).strip().upper()

    # Strike selection
    ss = doc.get("strike_selection", {})
    if "mode" in ss:
        parsed["strike_selection_mode"] = str(ss["mode"]).strip().upper()
    if "target_delta" in ss:
        parsed["target_delta"] = float(ss["target_delta"])

    # Strategy & Database
    strat = doc.get("strategy", {})
    if "name" in strat:
        parsed["strategy_name"] = str(strat["name"]).strip()
    if "firestore_credentials_path" in strat:
        parsed["firestore_credentials_path"] = str(strat["firestore_credentials_path"]).strip()
    if "firestore_collection" in strat:
        parsed["firestore_collection"] = str(strat["firestore_collection"]).strip()

    # Logging
    logging_elem = doc.get("logging", {})
    if "level" in logging_elem:
        parsed["log_level"] = str(logging_elem["level"]).strip().upper()

    # Indicators
    ind = doc.get("indicators", {})
    st = ind.get("supertrend", {})
    if "atr_period" in st:
        parsed["st_atr_period"] = int(st["atr_period"])
    if "factor" in st:
        parsed["st_factor"] = float(st["factor"])
    if "buffer_points" in st:
        parsed["st_buffer_points"] = float(st["buffer_points"])

    rsi_elem = ind.get("rsi", {})
    if "length" in rsi_elem:
        parsed["rsi_length"] = int(rsi_elem["length"])
    if "overbought" in rsi_elem:
        parsed["rsi_overbought"] = float(rsi_elem["overbought"])
    if "oversold" in rsi_elem:
        parsed["rsi_oversold"] = float(rsi_elem["oversold"])

    bb = ind.get("bollinger_bands", {})
    if "length" in bb:
        parsed["bb_length"] = int(bb["length"])
    if "multiplier" in bb:
        parsed["bb_mult"] = float(bb["multiplier"])

    # Timing
    timing = doc.get("timing", {})
    if "candle_interval_minutes" in timing:
        parsed["candle_interval_minutes"] = int(timing["candle_interval_minutes"])
    if "entry_cutoff_time" in timing:
        parsed["entry_cutoff_time"] = str(timing["entry_cutoff_time"]).strip()
    if "eod_exit_time" in timing:
        parsed["eod_exit_time"] = str(timing["eod_exit_time"]).strip()
    if "enforce_market_hours" in timing:
        parsed["enforce_market_hours"] = bool(timing["enforce_market_hours"])
    if "skip_first_candle" in timing:
        parsed["skip_first_candle"] = bool(timing["skip_first_candle"])
    if "warmup_candles" in timing:
        parsed["warmup_candles"] = int(timing["warmup_candles"])
    custom_holidays = timing.get("custom_holidays") or doc.get("custom_holidays")
    if custom_holidays is not None:
        parsed["custom_holidays"] = custom_holidays

    # Sizing settings
    sz = doc.get("sizing", {})
    if "mode" in sz:
        parsed["sizing_mode"] = str(sz["mode"]).strip().upper()
    if "use_broker_balance" in sz:
        parsed["sizing_use_broker_balance"] = bool(sz["use_broker_balance"])
    if "initial_capital" in sz:
        parsed["sizing_initial_capital"] = float(sz["initial_capital"])
    if "alloc_pct" in sz:
        parsed["sizing_alloc_pct"] = float(sz["alloc_pct"])
    if "base_lots" in sz:
        parsed["sizing_base_lots"] = int(sz["base_lots"])
    if "max_lots" in sz:
        parsed["sizing_max_lots"] = int(sz["max_lots"])
    if "profit_step_per_lot" in sz:
        parsed["sizing_profit_step_per_lot"] = float(sz["profit_step_per_lot"])
    if "min_trades_per_scale" in sz:
        parsed["sizing_min_trades_per_scale"] = int(sz["min_trades_per_scale"])
    if "step_down_dd_pct" in sz:
        parsed["sizing_step_down_dd_pct"] = float(sz["step_down_dd_pct"])

    # Backtest cost assumptions
    bt = doc.get("backtest", {}) or {}
    if "slippage_pct" in bt:
        parsed["backtest_slippage_pct"] = float(bt["slippage_pct"])

    # Portfolio settings
    pf = doc.get("portfolio", {})
    if isinstance(pf, dict):
        if "name" in pf:
            parsed["portfolio_name"] = str(pf["name"]).strip()
        if "strategies" in pf and isinstance(pf["strategies"], list):
            parsed["portfolio_strategies"] = pf["strategies"]

    return parsed


class StrategyConfig(BaseModel):
    """Configuration for a single strategy within the portfolio."""

    id: str
    name: str
    label: str = ""
    description: str = ""
    enabled: bool = True
    timeframe_minutes: int = 5
    max_trades_per_day: int = 1
    lots: int = 1  # FIXED-mode lot count for this strategy (DYNAMIC mode ignores it)
    strike_selection_mode: str = "DELTA"
    target_delta: float = 0.65
    entry_cutoff_time: str = "14:45"
    eod_exit_time: str = "15:20"
    skip_first_candle: bool = True
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize(self) -> "StrategyConfig":
        self.id = self.id.strip()
        self.name = self.name.strip()
        if not self.label:
            self.label = self.name
        self.strike_selection_mode = self.strike_selection_mode.strip().upper()
        pattern = re.compile(r"^\d{2}:\d{2}$")
        for field_name in ("entry_cutoff_time", "eod_exit_time"):
            val = getattr(self, field_name)
            if not pattern.match(val):
                raise ValueError(f"{self.id}.{field_name} must be HH:MM, got '{val}'")
        if self.timeframe_minutes < 1:
            raise ValueError(f"{self.id}.timeframe_minutes must be >= 1, got {self.timeframe_minutes}")
        if self.lots < 1:
            raise ValueError(f"{self.id}.lots must be >= 1, got {self.lots}")
        if self.strike_selection_mode not in ("DELTA", "PREMIUM"):
            raise ValueError(f"{self.id}.strike_selection_mode must be DELTA or PREMIUM")
        if not (0.05 <= self.target_delta <= 0.95):
            raise ValueError(f"{self.id}.target_delta must be between 0.05 and 0.95")
        return self

    @property
    def entry_cutoff_hhmm(self) -> tuple[int, int]:
        h, m = self.entry_cutoff_time.split(":")
        return int(h), int(m)

    @property
    def eod_exit_hhmm(self) -> tuple[int, int]:
        h, m = self.eod_exit_time.split(":")
        return int(h), int(m)


class Settings(BaseSettings):
    """
    Application Settings:
      - Secrets & credentials validated from .env
      - Strategy, indicators, timing, and trading parameters loaded from config/settings.yml
    """
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---- Secrets & Credentials (Loaded from .env) -------------
    kite_api_key: str
    kite_api_secret: str
    kite_access_token: str
    discord_webhook_url: str

    # ---- Live Trading Gate (from .env) -----------------------
    live_order_placement: bool = False

    # ---- Strategy & Application Parameters (from settings.yml) -
    strategy_name: str
    firestore_credentials_path: str
    firestore_collection: str

    # Trade settings
    lot_size: int
    max_trades_per_day: int
    product: str = "NRML"

    # Strike selection
    strike_selection_mode: str = "DELTA"
    target_delta: float = 0.65

    # Indicators
    st_atr_period: int
    st_factor: float
    st_buffer_points: float
    rsi_length: int
    rsi_overbought: float = 70.0
    rsi_oversold: float = 30.0
    bb_length: int
    bb_mult: float

    # Logging
    log_level: str

    # Timing
    candle_interval_minutes: int
    entry_cutoff_time: str
    eod_exit_time: str
    enforce_market_hours: bool = True
    skip_first_candle: bool = False
    warmup_candles: int = 250
    custom_holidays: list[dict[str, Any]] | dict[str, str] | None = None

    # Sizing settings
    sizing_mode: str = "DYNAMIC"
    sizing_use_broker_balance: bool = True
    sizing_initial_capital: float = 100000.0
    sizing_alloc_pct: float = 0.35
    sizing_base_lots: int = 1
    sizing_max_lots: int = 10
    sizing_profit_step_per_lot: float = 40000.0
    sizing_min_trades_per_scale: int = 40
    sizing_step_down_dd_pct: float = 12.0

    # Backtest cost assumptions (percent per side of option premium)
    backtest_slippage_pct: float = 0.5

    # Portfolio settings
    portfolio_name: str = "NIFTY_PORTFOLIO_V1"
    portfolio_strategies: list[StrategyConfig] = Field(default_factory=list)

    @classmethod
    def load(cls, yaml_path: str = SETTINGS_YML_PATH) -> "Settings":
        """
        Loads application settings merging .env credentials with config/settings.yml
        as the authoritative single source of truth.
        """
        yaml_settings = _load_yaml_settings(yaml_path)
        return cls(**yaml_settings)

    @field_validator("kite_api_key", "kite_api_secret", "kite_access_token", "discord_webhook_url")
    @classmethod
    def must_not_be_placeholder(cls, v: str, info) -> str:
        placeholders = {"your_api_key_here", "your_api_secret_here", "your_access_token_here"}
        if v.strip() in placeholders or v.strip() == "":
            raise ValueError(
                f"Field '{info.field_name}' has a placeholder/empty value. "
                "Please fill in your .env file."
            )
        return v.strip()

    @model_validator(mode="after")
    def validate_time_formats(self) -> "Settings":
        pattern = re.compile(r"^\d{2}:\d{2}$")
        for field_name in ("entry_cutoff_time", "eod_exit_time"):
            val = getattr(self, field_name)
            if not pattern.match(val):
                raise ValueError(f"{field_name} must be in HH:MM format, got '{val}'")
        if self.product not in ("MIS", "NRML"):
            raise ValueError(
                f"product must be 'MIS' or 'NRML', got '{self.product}'"
            )
        if self.strike_selection_mode not in ("DELTA", "PREMIUM"):
            raise ValueError(
                f"strike_selection_mode must be 'DELTA' or 'PREMIUM', got '{self.strike_selection_mode}'"
            )
        if not (0.05 <= self.target_delta <= 0.95):
            raise ValueError(
                f"target_delta must be between 0.05 and 0.95, got {self.target_delta}"
            )
        if not (0.0 <= self.rsi_oversold < self.rsi_overbought <= 100.0):
            raise ValueError(
                "indicators.rsi must satisfy 0 <= oversold < overbought <= 100, "
                f"got oversold={self.rsi_oversold} overbought={self.rsi_overbought}"
            )
        if not self.portfolio_strategies:
            self.portfolio_strategies = [
                StrategyConfig(
                    id="strategy_1",
                    name=self.strategy_name,
                    label=f"Strategy #1 — {self.strategy_name}",
                    description="Base CE/PE Breakout Strategy",
                    enabled=True,
                    timeframe_minutes=self.candle_interval_minutes,
                    max_trades_per_day=self.max_trades_per_day,
                    strike_selection_mode=self.strike_selection_mode,
                    target_delta=self.target_delta,
                    entry_cutoff_time=self.entry_cutoff_time,
                    eod_exit_time=self.eod_exit_time,
                    skip_first_candle=self.skip_first_candle,
                )
            ]
        return self

    @property
    def enabled_strategies(self) -> list[StrategyConfig]:
        """Return only enabled strategies in the portfolio."""
        return [s for s in self.portfolio_strategies if s.enabled]

    @property
    def entry_cutoff_hhmm(self) -> tuple[int, int]:
        h, m = self.entry_cutoff_time.split(":")
        return int(h), int(m)

    @property
    def eod_exit_hhmm(self) -> tuple[int, int]:
        h, m = self.eod_exit_time.split(":")
        return int(h), int(m)


# Singleton getter — imported or instantiated when needed
def get_settings(yaml_path: str = SETTINGS_YML_PATH) -> Settings:
    return Settings.load(yaml_path=yaml_path)
