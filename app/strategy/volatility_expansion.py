"""Volatility Expansion — trades a breakout out of a period of range
contraction, confirmed by ATR genuinely expanding (not just a single wide
bar) and relative volume picking up. Bollinger Bands double as both the
range-contraction reference (their width narrows during a squeeze) and the
breakout trigger (a close outside them, after that squeeze, is the
"breaks" part of "range contraction breaks").

Options-module-specific for now (the module's own spec is the only place
this exact combination is requested) — built entirely from indicators
already implemented for the other modules (Bollinger Bands, ATR, relative
volume), no new indicator math needed.
"""

from __future__ import annotations

import math
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.market_filter import MarketFilterConfig, evaluate_market_filter
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class VolatilityExpansionStrategy(Strategy):
    name = "options_volatility_expansion"

    def __init__(
        self,
        bollinger_period: int = 20,
        bollinger_num_std: float = 2.0,
        atr_period: int = 14,
        atr_lookback_bars: int = 5,
        atr_expansion_ratio: float = 1.2,
        default_quantity: int = 1,
        market_filter: MarketFilterConfig = MarketFilterConfig(min_relative_volume=1.3),
        relative_volume_period: int = 20,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.atr_lookback_bars = atr_lookback_bars
        self.atr_expansion_ratio = atr_expansion_ratio
        self.default_quantity = default_quantity
        self.market_filter = market_filter
        self._bollinger_spec = IndicatorSpec.bollinger(bollinger_period, bollinger_num_std)
        self._atr_spec = IndicatorSpec.atr(atr_period)
        self._relative_volume_spec = IndicatorSpec.relative_volume(relative_volume_period)
        self._stop_loss_manager = StopLossManager(stop_loss_config) if stop_loss_config is not None else None

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = {self._bollinger_spec, self._atr_spec}
        if self.market_filter.min_relative_volume is not None:
            specs.add(self._relative_volume_spec)
        if self._stop_loss_manager is not None:
            specs |= self._stop_loss_manager.required_indicators
        return specs

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        upper, middle, lower = snapshot.indicators[self._bollinger_spec]
        atr_series = snapshot.indicators[self._atr_spec]
        latest = snapshot.latest_candle

        upper_now, middle_now, lower_now = upper.latest, middle.latest, lower.latest
        atr_now = atr_series.latest
        atr_before = atr_series.prev(self.atr_lookback_bars)

        if any(math.isnan(v) for v in (upper_now, middle_now, lower_now, atr_now, atr_before)):
            return Signal.hold("not enough history for Bollinger/ATR yet")

        if position is not None:
            if position.direction == "LONG" and latest.close < middle_now:
                return Signal(SignalAction.EXIT, reason="reverted back through the middle band")
            if position.direction == "SHORT" and latest.close > middle_now:
                return Signal(SignalAction.EXIT, reason="reverted back through the middle band")
            return self._trailing_stop_signal(snapshot, position)

        atr_expanded = atr_now > atr_before * self.atr_expansion_ratio
        if not atr_expanded:
            return Signal.hold(f"ATR {atr_now:.2f} hasn't expanded vs {atr_before:.2f} {self.atr_lookback_bars} bars ago")

        if latest.close > upper_now:
            return self._entry_signal(snapshot, "LONG", f"range contraction broke upward, ATR expanded to {atr_now:.2f}")
        if latest.close < lower_now:
            return self._entry_signal(snapshot, "SHORT", f"range contraction broke downward, ATR expanded to {atr_now:.2f}")
        return Signal.hold()

    def _entry_signal(self, snapshot: MarketSnapshot, direction: str, reason: str) -> Signal:
        indicators = snapshot.indicators
        close = snapshot.latest_candle.close
        relative_volume_value = (
            indicators[self._relative_volume_spec].latest if self._relative_volume_spec in indicators else None
        )
        filter_result = evaluate_market_filter(self.market_filter, direction, close, relative_volume=relative_volume_value)
        if not filter_result.passed:
            return Signal.hold(filter_result.reason)

        action = SignalAction.BUY if direction == "LONG" else SignalAction.SELL
        return Signal(action, quantity=self.default_quantity, reason=reason)
