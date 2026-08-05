"""EMA Alignment — trades a sustained trend regime rather than a single
crossover event: enters when three EMAs are strictly stacked in trend
order (fast > mid > slow for an uptrend, reversed for a downtrend) and
exits the moment that ordering breaks, regardless of which pair
un-stacked first. Where EMACrossoverStrategy reacts to one crossover
event, this reacts to the STANDING alignment of all three — a stricter,
slower-to-enter, slower-to-exit filter on the same underlying idea.

Index-Futures-specific for now (the module's own spec is the only place
this exact pattern is requested); if Equity Intraday ever wants it too,
subclass this exactly like FuturesOpeningRangeBreakoutStrategy does for
ORB rather than duplicating the alignment logic.
"""

from __future__ import annotations

import math
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.market_filter import MarketFilterConfig, evaluate_market_filter
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class EMAAlignmentStrategy(Strategy):
    name = "futures_ema_alignment"

    def __init__(
        self,
        fast_period: int = 20,
        mid_period: int = 50,
        slow_period: int = 200,
        default_quantity: int = 1,
        market_filter: MarketFilterConfig = MarketFilterConfig(min_adx=20),
        adx_period: int = 14,
        relative_volume_period: int = 20,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.fast_period = fast_period
        self.mid_period = mid_period
        self.slow_period = slow_period
        self.default_quantity = default_quantity
        self.market_filter = market_filter
        self._fast_spec = IndicatorSpec.ema(fast_period)
        self._mid_spec = IndicatorSpec.ema(mid_period)
        self._slow_spec = IndicatorSpec.ema(slow_period)
        self._adx_spec = IndicatorSpec.adx(adx_period)
        self._relative_volume_spec = IndicatorSpec.relative_volume(relative_volume_period)
        self._stop_loss_manager = StopLossManager(stop_loss_config) if stop_loss_config is not None else None

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = {self._fast_spec, self._mid_spec, self._slow_spec}
        if self.market_filter.min_adx is not None:
            specs.add(self._adx_spec)
        if self.market_filter.min_relative_volume is not None:
            specs.add(self._relative_volume_spec)
        if self._stop_loss_manager is not None:
            specs |= self._stop_loss_manager.required_indicators
        return specs

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        indicators = snapshot.indicators
        fast = indicators[self._fast_spec].latest
        mid = indicators[self._mid_spec].latest
        slow = indicators[self._slow_spec].latest

        if any(math.isnan(v) for v in (fast, mid, slow)):
            return Signal.hold("not enough history for all three EMAs yet")

        aligned_up = fast > mid > slow
        aligned_down = fast < mid < slow

        if position is not None:
            if position.direction == "LONG" and not aligned_up:
                return Signal(SignalAction.EXIT, reason="EMA alignment broke (no longer fast > mid > slow)")
            if position.direction == "SHORT" and not aligned_down:
                return Signal(SignalAction.EXIT, reason="EMA alignment broke (no longer fast < mid < slow)")
            return self._trailing_stop_signal(snapshot, position)

        if aligned_up:
            return self._entry_signal(snapshot, "LONG", "EMAs aligned bullish (fast > mid > slow)")
        if aligned_down:
            return self._entry_signal(snapshot, "SHORT", "EMAs aligned bearish (fast < mid < slow)")
        return Signal.hold()

    def _entry_signal(self, snapshot: MarketSnapshot, direction: str, reason: str) -> Signal:
        indicators = snapshot.indicators
        close = snapshot.latest_candle.close
        adx_value = indicators[self._adx_spec].latest if self._adx_spec in indicators else None
        relative_volume_value = (
            indicators[self._relative_volume_spec].latest if self._relative_volume_spec in indicators else None
        )
        filter_result = evaluate_market_filter(
            self.market_filter, direction, close, adx=adx_value, relative_volume=relative_volume_value
        )
        if not filter_result.passed:
            return Signal.hold(filter_result.reason)

        action = SignalAction.BUY if direction == "LONG" else SignalAction.SELL
        return Signal(action, quantity=self.default_quantity, reason=reason)
