"""RSI + VWAP confirmation — momentum entries filtered by which side of the
day's volume-weighted average price the market is on.

RSI alone whipsaws on momentum blips; requiring price to also be on the
"right side" of VWAP (a level intraday traders treat as the line between
bullish and bearish control of the session) cuts out a chunk of those false
signals versus trading RSI in isolation.
"""

from __future__ import annotations

import math
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class RSIVWAPStrategy(Strategy):
    name = "rsi_vwap"

    def __init__(
        self,
        rsi_period: int = 14,
        bullish_threshold: float = 60.0,
        bearish_threshold: float = 40.0,
        default_quantity: int = 1,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.rsi_period = rsi_period
        self.bullish_threshold = bullish_threshold
        self.bearish_threshold = bearish_threshold
        self.default_quantity = default_quantity
        self._rsi_spec = IndicatorSpec.rsi(rsi_period)
        self._vwap_spec = IndicatorSpec.vwap()
        self._stop_loss_manager = StopLossManager(stop_loss_config) if stop_loss_config is not None else None

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = {self._rsi_spec, self._vwap_spec}
        if self._stop_loss_manager is not None:
            specs |= self._stop_loss_manager.required_indicators
        return specs

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        rsi = snapshot.indicators[self._rsi_spec]
        vwap = snapshot.indicators[self._vwap_spec]
        close = snapshot.latest_candle.close

        rsi_now, rsi_prev, vwap_now = rsi.latest, rsi.prev(1), vwap.latest
        if any(math.isnan(v) for v in (rsi_now, rsi_prev, vwap_now)):
            return Signal.hold("not enough history for RSI/VWAP yet")

        if position is None:
            crossed_bullish = rsi_prev <= self.bullish_threshold < rsi_now
            crossed_bearish = rsi_prev >= self.bearish_threshold > rsi_now

            if crossed_bullish and close > vwap_now:
                return Signal(
                    SignalAction.BUY,
                    quantity=self.default_quantity,
                    reason=f"RSI crossed above {self.bullish_threshold} with price above VWAP",
                )
            if crossed_bearish and close < vwap_now:
                return Signal(
                    SignalAction.SELL,
                    quantity=self.default_quantity,
                    reason=f"RSI crossed below {self.bearish_threshold} with price below VWAP",
                )
            return Signal.hold()

        if position.direction == "LONG" and (rsi_now < 50 or close < vwap_now):
            return Signal(SignalAction.EXIT, reason="momentum or VWAP confirmation lost")
        if position.direction == "SHORT" and (rsi_now > 50 or close > vwap_now):
            return Signal(SignalAction.EXIT, reason="momentum or VWAP confirmation lost")
        return self._trailing_stop_signal(snapshot, position)
