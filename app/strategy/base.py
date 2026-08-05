"""The Strategy interface every built-in strategy implements.

A strategy is a pure function of market state -> Signal. It never calls the
broker, never touches the DB — that separation is what makes on_bar()
unit-testable against a fixed candle sequence with zero live connection, and
what lets a position "belong" to whichever strategy opened it for its whole
life (the engine just keeps routing that position's bars to the same
strategy instance; switching the *active* strategy only changes who gets
consulted for brand-new entries).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional

from app.ingestion.candles import Candle
from app.strategy.indicators import IndicatorSpec


class SignalAction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    EXIT = "EXIT"
    HOLD = "HOLD"


@dataclass
class Signal:
    action: SignalAction
    quantity: int = 0
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    reason: str = ""

    @staticmethod
    def hold(reason: str = "") -> "Signal":
        return Signal(SignalAction.HOLD, reason=reason)


@dataclass
class OpenPosition:
    """What a strategy sees about the position it opened, if any is open."""

    direction: str  # LONG | SHORT
    quantity: int
    entry_price: float
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    # Optional: needed only by entry-anchored trailing stops (e.g. Chandelier
    # Exit's "highest high SINCE ENTRY" — see app/strategy/stop_loss.py).
    # None on every existing construction site keeps this fully additive;
    # a stop kind that needs it simply returns "not ready yet" without one.
    entry_time: Optional[datetime] = None


@dataclass
class MarketSnapshot:
    """Everything a strategy needs to decide on one bar close."""

    instrument_token: int
    tradingsymbol: str
    timeframe: timedelta
    candles: list[Candle]  # closed candles, oldest -> newest; candles[-1] is this bar close
    indicators: dict[IndicatorSpec, object]  # only the specs this strategy declared

    @property
    def latest_candle(self) -> Candle:
        return self.candles[-1]


class Strategy(ABC):
    name: str

    @property
    @abstractmethod
    def required_indicators(self) -> set[IndicatorSpec]:
        """Declared once so the Indicator Engine computes each spec exactly
        once per bar close and shares it across every strategy that needs it."""
        ...

    @abstractmethod
    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        ...

    @staticmethod
    def _stop_loss_or_target_hit(position: OpenPosition, candle: Candle) -> Optional[str]:
        """Shared exit check: did this bar's range touch the position's
        stop-loss or target? Returns a human-readable reason, or None."""
        if position.direction == "LONG":
            if position.stop_loss is not None and candle.low <= position.stop_loss:
                return f"stop-loss {position.stop_loss} hit"
            if position.target is not None and candle.high >= position.target:
                return f"target {position.target} hit"
        else:  # SHORT
            if position.stop_loss is not None and candle.high >= position.stop_loss:
                return f"stop-loss {position.stop_loss} hit"
            if position.target is not None and candle.low <= position.target:
                return f"target {position.target} hit"
        return None

    def _trailing_stop_signal(self, snapshot: MarketSnapshot, position: OpenPosition) -> "Signal":
        """Drop-in replacement for a bare `Signal.hold()` in the
        open-position branch, for any strategy that has no stop/target
        check of its own (a `self._stop_loss_manager` attribute, set from
        an optional `stop_loss_config` constructor param — see
        app/strategy/stop_loss.py). Checks the current stop for a breach
        first, then asks the manager for a tightened candidate. A strategy
        that already calls `_stop_loss_or_target_hit` itself should call
        `self._stop_loss_manager.compute(...)` directly instead, to avoid
        checking the same breach twice — see SupertrendStrategy/
        OpeningRangeBreakoutStrategy/MomentumBreakoutStrategy.

        Returns a bare `Signal.hold()` when no manager is configured
        (`_stop_loss_manager is None`, the default for every strategy) —
        zero behavior change for any caller that doesn't opt in."""
        manager = getattr(self, "_stop_loss_manager", None)
        if manager is None:
            return Signal.hold()
        hit_reason = self._stop_loss_or_target_hit(position, snapshot.latest_candle)
        if hit_reason:
            return Signal(SignalAction.EXIT, reason=hit_reason)
        new_stop = manager.compute(snapshot, position)
        if new_stop is not None:
            return Signal(SignalAction.HOLD, stop_loss=new_stop, reason=f"trailing stop ({manager.config.kind})")
        return Signal.hold()
