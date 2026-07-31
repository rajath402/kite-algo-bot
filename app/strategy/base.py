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
from datetime import timedelta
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
