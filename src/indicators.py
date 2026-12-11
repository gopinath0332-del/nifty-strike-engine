"""
src/indicators.py
=================
Pure-Python re-implementation of all Pine Script indicators used in the
NIFTY Options Buying Strategy v9.

All functions operate on a ``pandas.DataFrame`` with columns:
    open, high, low, close, volume

They append result columns in-place and return the same DataFrame so calls
can be chained.

Indicator mapping (Pine Script → Python)
-----------------------------------------
  ta.supertrend(factor, atrPeriod)         → supertrend()
  ta.rsi(close, rsiLength)                 → rsi()
  ta.sma + ta.stdev (Bollinger Bands)      → bollinger_bands()
  ta.pivot_point_levels("Traditional", D)  → traditional_pivots()
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


# ======================================================================
# Supertrend
# ======================================================================

def supertrend(
    df: pd.DataFrame,
    atr_period: int = 10,
    factor: float = 3.0,
    buffer_points: float = 0.0,
) -> pd.DataFrame:
    """
    Compute Supertrend and append columns:
        st          — Supertrend line value
        st_direction — -1 (bull / green) or +1 (bear / red)
        bull_trend  — bool: direction == -1
        bear_trend  — bool: direction == +1

    Mirrors Pine Script: ``[st, direction] = ta.supertrend(factor, atrPeriod)``
    where direction < 0 is Bullish (-1) and direction > 0 is Bearish (+1).
    """
    high = df["high"].values
    low = df["low"].values
    close = df["close"].values
    n = len(df)

    if n < atr_period:
        df["st"] = np.nan
        df["st_direction"] = np.nan
        df["bull_trend"] = False
        df["bear_trend"] = False
        return df

    # True Range (TR)
    tr = np.zeros(n)
    tr[0] = high[0] - low[0]
    for i in range(1, n):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))

    # Wilder's Smoothing for ATR (matches TradingView ta.atr)
    atr = np.zeros(n)
    atr[atr_period - 1] = np.mean(tr[:atr_period])
    for i in range(atr_period, n):
        atr[i] = (atr[i - 1] * (atr_period - 1) + tr[i]) / atr_period

    hl2 = (high + low) / 2
    upper_raw = hl2 + factor * atr
    lower_raw = hl2 - factor * atr

    final_upper = np.zeros(n)
    final_lower = np.zeros(n)
    st_line = np.zeros(n)
    direction = np.ones(n)  # default 1 (bearish)

    # Initialize at first valid ATR index
    init_idx = atr_period - 1
    final_upper[init_idx] = upper_raw[init_idx]
    final_lower[init_idx] = lower_raw[init_idx]

    for i in range(init_idx + 1, n):
        # Upper band ratcheting
        if upper_raw[i] < final_upper[i - 1] or close[i - 1] > final_upper[i - 1]:
            final_upper[i] = upper_raw[i]
        else:
            final_upper[i] = final_upper[i - 1]

        # Lower band ratcheting
        if lower_raw[i] > final_lower[i - 1] or close[i - 1] < final_lower[i - 1]:
            final_lower[i] = lower_raw[i]
        else:
            final_lower[i] = final_lower[i - 1]

        # Trend direction with optional whipsaw buffer
        if direction[i - 1] == 1:
            direction[i] = -1 if close[i] > (final_upper[i] + buffer_points) else 1
        else:
            direction[i] = 1 if close[i] < (final_lower[i] - buffer_points) else -1

        st_line[i] = final_lower[i] if direction[i] == -1 else final_upper[i]

    df["st"] = st_line
    df["st_direction"] = direction
    df["bull_trend"] = direction == -1
    df["bear_trend"] = direction == 1
    return df


# ======================================================================
# RSI
# ======================================================================

def rsi(df: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    """
    Append ``rsi`` column.
    Mirrors: ``ta.rsi(close, rsiLength)``
    Uses Wilder's smoothing (same as Pine Script / TradingView).
    """
    close  = df["close"]
    delta  = close.diff()
    gain   = delta.clip(lower=0)
    loss   = (-delta).clip(lower=0)

    avg_gain = gain.ewm(alpha=1 / length, min_periods=length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / length, min_periods=length, adjust=False).mean()

    rs         = avg_gain / avg_loss.replace(0, np.nan)
    df["rsi"]  = 100 - (100 / (1 + rs))
    return df


# ======================================================================
# Bollinger Bands
# ======================================================================

def bollinger_bands(
    df: pd.DataFrame,
    length: int = 20,
    mult: float = 2.0,
) -> pd.DataFrame:
    """
    Append ``bb_basis``, ``bb_upper``, ``bb_lower`` columns.
    Mirrors Pine Script SMA + StdDev Bollinger Bands.
    """
    close         = df["close"]
    basis         = close.rolling(length).mean()
    dev           = close.rolling(length).std(ddof=0)   # population std, same as Pine

    df["bb_basis"] = basis
    df["bb_upper"] = basis + mult * dev
    df["bb_lower"] = basis - mult * dev
    return df


# ======================================================================
# Traditional Pivot Points (Daily)
# ======================================================================

def traditional_pivots(
    df: pd.DataFrame,
    daily_pivots: dict[str, float] | None = None,
    cpr_narrow_threshold: float = 0.2,
) -> pd.DataFrame:
    """
    Compute Traditional Daily Pivot Points and Central Pivot Range (CPR),
    appending columns:
        pivot, r1, s1, cpr_bc, cpr_tc, cpr_width_pct, cpr_is_narrow

    If daily_pivots is provided (e.g. {"pivot": P, "r1": R1, "s1": S1,
    "prev_high": H, "prev_low": L}), it uses those official values directly
    (matching TradingView exactly).
    Otherwise, falls back to computing from df grouped by 'date' shifted by 1.

    Requires df to have a ``date`` column (date portion of IST timestamp)
    for grouping when daily_pivots is None.
    """
    if daily_pivots is not None and "pivot" in daily_pivots:
        p = float(daily_pivots.get("pivot", np.nan))
        df["pivot"] = p
        df["r1"]    = float(daily_pivots.get("r1", np.nan))
        df["s1"]    = float(daily_pivots.get("s1", np.nan))
        if "prev_high" in daily_pivots and "prev_low" in daily_pivots and pd.notna(p) and p != 0:
            ph = float(daily_pivots["prev_high"])
            pl = float(daily_pivots["prev_low"])
            bc = (ph + pl) / 2.0
            tc = 2.0 * p - bc
            width_pct = (abs(tc - bc) / p) * 100.0
            df["cpr_bc"] = bc
            df["cpr_tc"] = tc
            df["cpr_width_pct"] = width_pct
            df["cpr_is_narrow"] = bool(width_pct <= cpr_narrow_threshold)
        else:
            df["cpr_bc"] = np.nan
            df["cpr_tc"] = np.nan
            df["cpr_width_pct"] = np.nan
            df["cpr_is_narrow"] = False
        return df

    if "date" not in df.columns:
        raise ValueError("DataFrame must have a 'date' column (date portion of IST timestamp)")

    daily = (
        df.groupby("date")
        .agg(prev_high=("high", "max"), prev_low=("low", "min"), prev_close=("close", "last"))
        .shift(1)          # previous day values
    )

    # Map back to intraday rows
    df = df.join(daily, on="date")

    p  = (df["prev_high"] + df["prev_low"] + df["prev_close"]) / 3
    bc = (df["prev_high"] + df["prev_low"]) / 2
    tc = 2 * p - bc
    width_pct = ((tc - bc).abs() / p.replace(0, np.nan)) * 100.0

    df["pivot"] = p
    df["r1"]    = 2 * p - df["prev_low"]
    df["s1"]    = 2 * p - df["prev_high"]
    df["cpr_bc"] = bc
    df["cpr_tc"] = tc
    df["cpr_width_pct"] = width_pct
    df["cpr_is_narrow"] = width_pct <= cpr_narrow_threshold

    df.drop(columns=["prev_high", "prev_low", "prev_close"], inplace=True)
    return df


# ======================================================================
# Williams %R
# ======================================================================

def williams_r(df: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    """
    Append ``williams_r`` column.
    Mirrors TradingView ``ta.wpr(length)``:
        %R = (Highest High(n) - Close) / (Highest High(n) - Lowest Low(n)) * -100
    Ranges from 0 (strongest/overbought) to -100 (weakest/oversold).
    """
    highest_high = df["high"].rolling(length).max()
    lowest_low = df["low"].rolling(length).min()
    denom = (highest_high - lowest_low).replace(0, np.nan)
    df["williams_r"] = ((highest_high - df["close"]) / denom) * -100.0
    return df


# ======================================================================
# EMA & CCI
# ======================================================================

def ema(df: pd.DataFrame, length: int = 200) -> pd.DataFrame:
    """
    Append ``ema`` column.
    Mirrors TradingView ``ta.ema(close, length)``.
    """
    df["ema"] = df["close"].ewm(span=length, adjust=False, min_periods=length).mean()
    return df


def cci(df: pd.DataFrame, length: int = 20) -> pd.DataFrame:
    """
    Append ``cci`` column.
    Mirrors TradingView ``ta.cci(hlc3, length)``:
        CCI = (TP - SMA(TP, n)) / (0.015 * MeanDeviation(TP, n))
    """
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    sma_tp = tp.rolling(length).mean()
    mean_dev = tp.rolling(length).apply(
        lambda x: np.mean(np.abs(x - np.mean(x))),
        raw=True,
    )
    denom = (0.015 * mean_dev).replace(0, np.nan)
    df["cci"] = (tp - sma_tp) / denom
    return df


# ======================================================================
# Convenience: apply all indicators in one call
# ======================================================================

def apply_all(
    df: pd.DataFrame,
    st_atr_period: int = 10,
    st_factor: float = 3.0,
    st_buffer_points: float = 0.0,
    rsi_length: int = 14,
    bb_length: int = 20,
    bb_mult: float = 2.0,
    williams_r_length: int | None = None,
    ema_length: int | None = None,
    cci_length: int | None = None,
    cpr_narrow_threshold: float = 0.2,
    daily_pivots: dict[str, float] | None = None,
) -> pd.DataFrame:
    """Apply Supertrend, RSI, Bollinger Bands, Pivots/CPR, and optional indicators to df."""
    df = supertrend(df, atr_period=st_atr_period, factor=st_factor, buffer_points=st_buffer_points)
    df = rsi(df, length=rsi_length)
    df = bollinger_bands(df, length=bb_length, mult=bb_mult)
    df = traditional_pivots(
        df,
        daily_pivots=daily_pivots,
        cpr_narrow_threshold=cpr_narrow_threshold,
    )
    if williams_r_length is not None:
        df = williams_r(df, length=williams_r_length)
    if ema_length is not None:
        df = ema(df, length=ema_length)
    if cci_length is not None:
        df = cci(df, length=cci_length)
    return df

