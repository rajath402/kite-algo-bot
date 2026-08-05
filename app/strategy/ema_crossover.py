"""EMA Crossover (9/21) — classic trend-following.

Buys when the fast EMA crosses above the slow one, sells short on the
opposite cross, and exits an open position on the reverse crossover. No
independent stop-loss/target: the exit signal IS the opposite crossover.
Simplest of the five built-in strategies to understand; whipsaws in
sideways/choppy markets — that trade-off is the point of shipping it
alongside strategies that behave differently in that regime (e.g. RSI+VWAP,
Bollinger breakout).
"""

from __future__ import annotations

import math
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class EMACrossoverStrategy(Strategy):
    name = "ema_crossover"

    def __init__(
        self,
        fast_period: int = 9,
        slow_period: int = 21,
        default_quantity: int = 1,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.fast_period = fast_period
        self.slow_period = slow_period
        self.default_quantity = default_quantity
        self._fast_spec = IndicatorSpec.ema(fast_period)
        self._slow_spec = IndicatorSpec.ema(slow_period)
        self._stop_loss_manager = StopLossManager(stop_loss_config) if stop_loss_config is not None else None

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = {self._fast_spec, self._slow_spec}
        if self._stop_loss_manager is not None:
            specs |= self._stop_loss_manager.required_indicators
        return specs

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        fast = snapshot.indicators[self._fast_spec]
        slow = snapshot.indicators[self._slow_spec]

        fast_now, fast_prev = fast.latest, fast.prev(1)
        slow_now, slow_prev = slow.latest, slow.prev(1)

        if any(math.isnan(v) for v in (fast_now, fast_prev, slow_now, slow_prev)):
            return Signal.hold("not enough history for both EMAs yet")

        crossed_up = fast_prev <= slow_prev and fast_now > slow_now
        crossed_down = fast_prev >= slow_prev and fast_now < slow_now

        if position is None:
            if crossed_up:
                return Signal(SignalAction.BUY, quantity=self.default_quantity, reason="EMA9 crossed above EMA21")
            if crossed_down:
                return Signal(SignalAction.SELL, quantity=self.default_quantity, reason="EMA9 crossed below EMA21")
            return Signal.hold()

        if position.direction == "LONG" and crossed_down:
            return Signal(SignalAction.EXIT, reason="EMA9 crossed back below EMA21")
        if position.direction == "SHORT" and crossed_up:
            return Signal(SignalAction.EXIT, reason="EMA9 crossed back above EMA21")
        return self._trailing_stop_signal(snapshot, position)
