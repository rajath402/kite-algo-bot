"""Pure liquidity/volatility pre-filter for watchlist candidates — no DB, no
Kite calls, fully unit-testable against synthetic daily candles. Used by
app/selection/selector.py to drop dead/illiquid names before ever asking a
strategy whether it wants to trade one.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from app.ingestion.candles import Candle
from app.strategy.indicators import atr


@dataclass(frozen=True)
class LiquidityVolatilityThresholds:
    min_avg_volume: float
    min_atr_pct: float


def compute_avg_volume(daily_candles: list[Candle], lookback_days: int) -> float:
    window = daily_candles[-lookback_days:] if lookback_days > 0 else daily_candles
    if not window:
        return 0.0
    return sum(c.volume for c in window) / len(window)


def compute_atr_pct(daily_candles: list[Candle], atr_period: int) -> float:
    """ATR expressed as a percentage of the latest close, so it's comparable
    across stocks at very different price levels."""
    if len(daily_candles) <= atr_period:
        return 0.0
    latest_atr = atr(daily_candles, atr_period).latest
    latest_close = daily_candles[-1].close
    if latest_close <= 0 or math.isnan(latest_atr):
        return 0.0
    return (latest_atr / latest_close) * 100


def passes_filter(avg_volume: float, atr_pct: float, thresholds: LiquidityVolatilityThresholds) -> bool:
    return avg_volume >= thresholds.min_avg_volume and atr_pct >= thresholds.min_atr_pct
