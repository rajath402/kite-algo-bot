"""StopLossManager: the shared component every strategy's trailing stop
should go through, instead of each strategy computing its own candidate
inline (the one place that had drifted — see SupertrendStrategy before this
module existed). A strategy holds an optional StopLossConfig; on every bar
it asks the manager for a new candidate and, if one comes back, emits it as
a HOLD carrying that stop_loss (see app/strategy/trailing_stop.py's
docstring for how the engine/backtester turn that into a DB update with no
order placed).

Every kind except "fixed" is routed through trail_stop() — the existing,
already-tested tighten-only guard — so "never widen risk, never move the
stop against the trade" is enforced in exactly one place regardless of
which kind produced the raw candidate, not re-implemented per kind.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition
from app.strategy.indicators import IndicatorSpec
from app.strategy.trailing_stop import trail_stop

_KNOWN_KINDS = {"fixed", "atr", "swing", "supertrend", "chandelier"}


@dataclass(frozen=True)
class StopLossConfig:
    kind: str  # "fixed" | "atr" | "swing" | "supertrend" | "chandelier"
    atr_period: int = 14
    atr_multiplier: float = 3.0
    swing_lookback_bars: int = 10
    supertrend_period: int = 10
    supertrend_multiplier: float = 3.0


class StopLossManager:
    def __init__(self, config: StopLossConfig):
        if config.kind not in _KNOWN_KINDS:
            raise ValueError(f"Unknown stop-loss kind {config.kind!r} — expected one of {sorted(_KNOWN_KINDS)}")
        self.config = config
        self._atr_spec = IndicatorSpec.atr(config.atr_period)
        self._supertrend_spec = IndicatorSpec.supertrend(config.supertrend_period, config.supertrend_multiplier)

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        if self.config.kind == "atr":
            return {self._atr_spec}
        if self.config.kind == "supertrend":
            return {self._supertrend_spec}
        if self.config.kind == "chandelier":
            return {self._atr_spec}
        return set()  # "fixed" and "swing" need no declared indicators — swing reads raw candles directly

    def compute(self, snapshot: MarketSnapshot, position: OpenPosition) -> Optional[float]:
        """Returns a new, already-tightened stop_loss value, or None if
        this kind doesn't trail, isn't ready yet (not enough history), or
        the candidate wouldn't tighten anything."""
        candidate = self._candidate(snapshot, position)
        if candidate is None or math.isnan(candidate):
            return None
        return trail_stop(position.direction, position.stop_loss, candidate)

    def _candidate(self, snapshot: MarketSnapshot, position: OpenPosition) -> Optional[float]:
        kind = self.config.kind
        if kind == "fixed":
            return None
        if kind == "atr":
            return self._atr_candidate(snapshot, position)
        if kind == "swing":
            return self._swing_candidate(snapshot, position)
        if kind == "supertrend":
            return self._supertrend_candidate(snapshot)
        return self._chandelier_candidate(snapshot, position)

    def _atr_candidate(self, snapshot: MarketSnapshot, position: OpenPosition) -> Optional[float]:
        atr_value = snapshot.indicators[self._atr_spec].latest
        if math.isnan(atr_value):
            return None
        close = snapshot.latest_candle.close
        offset = atr_value * self.config.atr_multiplier
        return close - offset if position.direction == "LONG" else close + offset

    def _swing_candidate(self, snapshot: MarketSnapshot, position: OpenPosition) -> Optional[float]:
        window = snapshot.candles[-self.config.swing_lookback_bars :]
        if not window:
            return None
        if position.direction == "LONG":
            return min(c.low for c in window)
        return max(c.high for c in window)

    def _supertrend_candidate(self, snapshot: MarketSnapshot) -> Optional[float]:
        values = snapshot.indicators[self._supertrend_spec]
        latest = values[-1] if values else None
        return latest.line if latest is not None else None

    def _chandelier_candidate(self, snapshot: MarketSnapshot, position: OpenPosition) -> Optional[float]:
        if position.entry_time is None:
            return None
        atr_value = snapshot.indicators[self._atr_spec].latest
        if math.isnan(atr_value):
            return None
        since_entry = [c for c in snapshot.candles if c.start_time >= position.entry_time]
        if not since_entry:
            return None
        offset = atr_value * self.config.atr_multiplier
        if position.direction == "LONG":
            return max(c.high for c in since_entry) - offset
        return min(c.low for c in since_entry) + offset
