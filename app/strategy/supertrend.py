"""Supertrend — a single ATR-based line that flips between sitting below
price (uptrend, acts as a buy signal + trailing reference) and above price
(downtrend, sell signal). Popular for its simplicity: one line to watch,
and the flip itself is both the entry and exit signal.
"""

from __future__ import annotations

from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec


class SupertrendStrategy(Strategy):
    name = "supertrend"

    def __init__(self, period: int = 10, multiplier: float = 3.0, default_quantity: int = 1):
        self.period = period
        self.multiplier = multiplier
        self.default_quantity = default_quantity
        self._spec = IndicatorSpec.supertrend(period, multiplier)

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        return {self._spec}

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        values = snapshot.indicators[self._spec]
        latest = values[-1]
        previous = values[-2] if len(values) >= 2 else None

        if latest is None or previous is None:
            return Signal.hold("not enough history for Supertrend yet")

        if position is not None:
            hit_reason = self._stop_loss_or_target_hit(position, snapshot.latest_candle)
            if hit_reason:
                return Signal(SignalAction.EXIT, reason=hit_reason)

            if position.direction == "LONG" and latest.direction == "down":
                return Signal(SignalAction.EXIT, reason="Supertrend flipped down")
            if position.direction == "SHORT" and latest.direction == "up":
                return Signal(SignalAction.EXIT, reason="Supertrend flipped up")
            return Signal.hold()

        flipped_up = previous.direction == "down" and latest.direction == "up"
        flipped_down = previous.direction == "up" and latest.direction == "down"

        if flipped_up:
            return Signal(
                SignalAction.BUY,
                quantity=self.default_quantity,
                stop_loss=latest.line,
                reason="Supertrend flipped up",
            )
        if flipped_down:
            return Signal(
                SignalAction.SELL,
                quantity=self.default_quantity,
                stop_loss=latest.line,
                reason="Supertrend flipped down",
            )
        return Signal.hold()
