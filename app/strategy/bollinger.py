"""Bollinger Band breakout — trades continuation when price closes outside
its normal volatility band, and exits on reversion back through the middle
band (the moving average), which is the signal that the breakout has
lost steam.
"""

from __future__ import annotations

import math
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class BollingerBreakoutStrategy(Strategy):
    name = "bollinger_breakout"

    def __init__(
        self,
        period: int = 20,
        num_std: float = 2.0,
        default_quantity: int = 1,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.period = period
        self.num_std = num_std
        self.default_quantity = default_quantity
        self._spec = IndicatorSpec.bollinger(period, num_std)
        self._stop_loss_manager = StopLossManager(stop_loss_config) if stop_loss_config is not None else None

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = {self._spec}
        if self._stop_loss_manager is not None:
            specs |= self._stop_loss_manager.required_indicators
        return specs

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        upper, middle, lower = snapshot.indicators[self._spec]
        close = snapshot.latest_candle.close
        upper_now, middle_now, lower_now = upper.latest, middle.latest, lower.latest

        if any(math.isnan(v) for v in (upper_now, middle_now, lower_now)):
            return Signal.hold("not enough history for Bollinger Bands yet")

        if position is None:
            if close > upper_now:
                return Signal(SignalAction.BUY, quantity=self.default_quantity, reason="closed above upper band")
            if close < lower_now:
                return Signal(SignalAction.SELL, quantity=self.default_quantity, reason="closed below lower band")
            return Signal.hold()

        if position.direction == "LONG" and close < middle_now:
            return Signal(SignalAction.EXIT, reason="reverted back through the middle band")
        if position.direction == "SHORT" and close > middle_now:
            return Signal(SignalAction.EXIT, reason="reverted back through the middle band")
        return self._trailing_stop_signal(snapshot, position)
