"""Momentum Breakout — trades a decisive break of a well-known level: the
STRONGER (farther) of {yesterday's high/low, the day's CPR pivot R1/S1}
on each side, so a move only counts as a breakout once it clears the more
significant of the two boundaries, not just whichever is nearer and
weaker. Stop-loss sits at the opposite boundary (the level being
defended); target is a 1:1 reward-to-risk multiple of the distance from
entry to that stop — same conservative default as ORB.

Generic (not futures-specific) since both the Index Futures and Equity
Intraday modules ask for this same "previous day high/low, CPR/pivot
breakout" pattern — a futures-flavored subclass with tuned defaults
follows below; an equity one can do the same later without touching this
class.
"""

from __future__ import annotations

import math
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.market_filter import MarketFilterConfig, evaluate_market_filter
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class MomentumBreakoutStrategy(Strategy):
    name = "momentum_breakout"

    def __init__(
        self,
        default_quantity: int = 1,
        market_filter: MarketFilterConfig = MarketFilterConfig(),
        adx_period: int = 14,
        relative_volume_period: int = 20,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.default_quantity = default_quantity
        self.market_filter = market_filter
        self._prev_day_spec = IndicatorSpec.previous_day_high_low()
        self._pivot_spec = IndicatorSpec.cpr_pivot()
        self._adx_spec = IndicatorSpec.adx(adx_period)
        self._relative_volume_spec = IndicatorSpec.relative_volume(relative_volume_period)
        self._stop_loss_manager = StopLossManager(stop_loss_config) if stop_loss_config is not None else None

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = {self._prev_day_spec, self._pivot_spec}
        if self.market_filter.min_adx is not None:
            specs.add(self._adx_spec)
        if self.market_filter.min_relative_volume is not None:
            specs.add(self._relative_volume_spec)
        if self._stop_loss_manager is not None:
            specs |= self._stop_loss_manager.required_indicators
        return specs

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        prev_high_series, prev_low_series = snapshot.indicators[self._prev_day_spec]
        pivot = snapshot.indicators[self._pivot_spec][-1]
        prev_high, prev_low = prev_high_series.latest, prev_low_series.latest

        if pivot is None or math.isnan(prev_high) or math.isnan(prev_low):
            return Signal.hold("no previous session levels yet")

        latest = snapshot.latest_candle

        if position is not None:
            reason = self._stop_loss_or_target_hit(position, latest)
            if reason:
                return Signal(SignalAction.EXIT, reason=reason)
            if self._stop_loss_manager is not None:
                new_stop = self._stop_loss_manager.compute(snapshot, position)
                if new_stop is not None:
                    return Signal(SignalAction.HOLD, stop_loss=new_stop, reason=f"trailing stop ({self._stop_loss_manager.config.kind})")
            return Signal.hold()

        resistance = max(prev_high, pivot.r1)
        support = min(prev_low, pivot.s1)

        if latest.close > resistance:
            return self._entry_signal(snapshot, "LONG", resistance, support, f"broke above resistance {resistance:.2f}")
        if latest.close < support:
            return self._entry_signal(snapshot, "SHORT", resistance, support, f"broke below support {support:.2f}")
        return Signal.hold()

    def _entry_signal(
        self, snapshot: MarketSnapshot, direction: str, resistance: float, support: float, reason: str
    ) -> Signal:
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

        if direction == "LONG":
            stop_loss = support
            target = close + (close - stop_loss)
            return Signal(SignalAction.BUY, quantity=self.default_quantity, stop_loss=stop_loss, target=target, reason=reason)

        stop_loss = resistance
        target = close - (stop_loss - close)
        return Signal(SignalAction.SELL, quantity=self.default_quantity, stop_loss=stop_loss, target=target, reason=reason)


class FuturesMomentumBreakoutStrategy(MomentumBreakoutStrategy):
    """Index Futures' Momentum Breakout: volume confirmation required by
    default. Distinct `name` keeps it scored separately from any future
    equity variant of the same pattern."""

    name = "futures_momentum_breakout"

    def __init__(self, **kwargs):
        kwargs.setdefault("market_filter", MarketFilterConfig(min_relative_volume=1.3))
        super().__init__(**kwargs)
