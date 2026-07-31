"""Opening Range Breakout (ORB) — trades a break of the first N minutes'
high/low of the trading session. Simple, session-scoped, intuitive: no
indicators required, just the day's own early range.

Stop-loss is set at the opposite side of the opening range, and target uses
a 1:1 reward-to-risk multiple of the range width — a conservative, easy-to-
explain default a beginner can reason about and later tune.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Optional

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec


class OpeningRangeBreakoutStrategy(Strategy):
    name = "orb"

    def __init__(
        self,
        opening_range_minutes: int = 15,
        market_open: time = time(9, 15),
        default_quantity: int = 1,
    ):
        self.opening_range_minutes = opening_range_minutes
        self.market_open = market_open
        self.default_quantity = default_quantity

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        return set()  # ORB only needs the session's own early candles

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        candles = snapshot.candles
        if not candles:
            return Signal.hold("no candles yet")

        latest = candles[-1]
        session_open = datetime.combine(latest.start_time.date(), self.market_open)
        range_end = session_open + timedelta(minutes=self.opening_range_minutes)

        if latest.start_time < range_end:
            return Signal.hold("opening range still forming")

        range_high, range_low = self._opening_range(candles, session_open, range_end)
        if range_high is None:
            return Signal.hold("no opening-range candles found for today")

        if position is not None:
            reason = self._stop_loss_or_target_hit(position, latest)
            if reason:
                return Signal(SignalAction.EXIT, reason=reason)
            return Signal.hold()

        range_width = range_high - range_low
        if latest.close > range_high:
            return Signal(
                SignalAction.BUY,
                quantity=self.default_quantity,
                stop_loss=range_low,
                target=latest.close + range_width,
                reason=f"broke above opening range high {range_high}",
            )
        if latest.close < range_low:
            return Signal(
                SignalAction.SELL,
                quantity=self.default_quantity,
                stop_loss=range_high,
                target=latest.close - range_width,
                reason=f"broke below opening range low {range_low}",
            )
        return Signal.hold()

    @staticmethod
    def _opening_range(
        candles: list[Candle], session_open: datetime, range_end: datetime
    ) -> tuple[Optional[float], Optional[float]]:
        session_date = session_open.date()
        opening_candles = [
            c for c in candles if c.start_time.date() == session_date and session_open <= c.start_time < range_end
        ]
        if not opening_candles:
            return None, None
        return max(c.high for c in opening_candles), min(c.low for c in opening_candles)
