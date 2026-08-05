"""Shared, configurable pre-entry gate: "only allow a new trade when market
conditions satisfy these rules" (per the shared-features spec: trend/ADX/
relative-volume/EMA-alignment/VWAP/Supertrend confirmation).

Deliberately a plain function individual strategies call themselves before
returning a BUY/SELL signal — the same pattern Strategy._stop_loss_or_target_hit()
already uses for the shared SL/target check — rather than something the
engine injects automatically into every strategy's decision. That keeps
the five existing equity strategies completely unaffected: the filter is
opt-in per strategy, not a global pipeline stage. New strategies (starting
with the Index Futures module) declare whichever of these values they need
as IndicatorSpecs and pass the resulting numbers in here; each gate is
independently disabled by leaving its threshold at None/False, so
"applicable filters" per the spec becomes "whichever config fields are set."
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class MarketFilterConfig:
    min_adx: Optional[float] = None  # trend-strength floor; None disables this gate
    min_relative_volume: Optional[float] = None  # e.g. 1.5 = must be trading 1.5x its recent average volume
    min_atr_pct: Optional[float] = None  # volatility floor, ATR as % of price — same convention as
    # app/selection/screener.py::compute_atr_pct, so a breakout isn't traded in a dead-quiet market
    require_ema_alignment: bool = False  # fast > mid > slow for LONG, reversed for SHORT
    require_price_vs_vwap: bool = False  # price above VWAP for LONG, below for SHORT
    require_supertrend_direction: bool = False  # Supertrend's own direction must match the trade direction


@dataclass(frozen=True)
class MarketFilterResult:
    passed: bool
    reason: str


def evaluate_market_filter(
    config: MarketFilterConfig,
    direction: str,  # "LONG" | "SHORT" — the trade direction being considered, not yet opened
    close: float,
    adx: Optional[float] = None,
    relative_volume: Optional[float] = None,
    atr_pct: Optional[float] = None,
    ema_fast: Optional[float] = None,
    ema_mid: Optional[float] = None,
    ema_slow: Optional[float] = None,
    vwap: Optional[float] = None,
    supertrend_direction: Optional[str] = None,
) -> MarketFilterResult:
    """Checks every gate `config` has enabled, in a fixed order, returning
    the first failure's reason (so a rejected entry has one clear
    explanation to log, matching this app's existing "why was this
    (not) selected" logging convention — see WatchlistInstrument.last_decision_detail)."""
    if config.min_adx is not None:
        if adx is None or math.isnan(adx):
            return MarketFilterResult(False, "ADX not available yet")
        if adx < config.min_adx:
            return MarketFilterResult(False, f"ADX {adx:.1f} below minimum {config.min_adx}")

    if config.min_relative_volume is not None:
        if relative_volume is None or math.isnan(relative_volume):
            return MarketFilterResult(False, "relative volume not available yet")
        if relative_volume < config.min_relative_volume:
            return MarketFilterResult(
                False, f"relative volume {relative_volume:.2f}x below minimum {config.min_relative_volume}x"
            )

    if config.min_atr_pct is not None:
        if atr_pct is None or math.isnan(atr_pct):
            return MarketFilterResult(False, "ATR% not available yet")
        if atr_pct < config.min_atr_pct:
            return MarketFilterResult(False, f"ATR% {atr_pct:.2f} below minimum {config.min_atr_pct:.2f}")

    if config.require_ema_alignment:
        if any(v is None or math.isnan(v) for v in (ema_fast, ema_mid, ema_slow)):
            return MarketFilterResult(False, "EMA alignment not available yet")
        aligned_up = ema_fast > ema_mid > ema_slow
        aligned_down = ema_fast < ema_mid < ema_slow
        if direction == "LONG" and not aligned_up:
            return MarketFilterResult(False, "EMAs not aligned bullish (fast > mid > slow)")
        if direction == "SHORT" and not aligned_down:
            return MarketFilterResult(False, "EMAs not aligned bearish (fast < mid < slow)")

    if config.require_price_vs_vwap:
        if vwap is None or math.isnan(vwap):
            return MarketFilterResult(False, "VWAP not available yet")
        if direction == "LONG" and close <= vwap:
            return MarketFilterResult(False, f"price {close} not above VWAP {vwap:.2f}")
        if direction == "SHORT" and close >= vwap:
            return MarketFilterResult(False, f"price {close} not below VWAP {vwap:.2f}")

    if config.require_supertrend_direction:
        if supertrend_direction is None:
            return MarketFilterResult(False, "Supertrend not available yet")
        expected = "up" if direction == "LONG" else "down"
        if supertrend_direction != expected:
            return MarketFilterResult(False, f"Supertrend direction is {supertrend_direction!r}, need {expected!r}")

    return MarketFilterResult(True, "market filter passed")
