"""VWAP Pullback — trend-following entries that wait for a shallow pullback
toward the session VWAP before firing, rather than chasing the initial
move. Requires a trend context (price above both VWAP and a confirming
EMA for longs, below both for shorts), a pullback that comes within
`pullback_pct`% of VWAP, and a confirmation bar that breaks back through
the pullback bar's own high/low before entering. Mirrored for shorts.

Exits the moment price closes back through VWAP against the position —
VWAP loses its meaning as "the side the market is in control of" the
instant price crosses it, regardless of how the position got there.

Generic (not futures-specific) since both the Index Futures and Equity
Intraday modules ask for this same pattern — a futures-flavored subclass
with tuned defaults follows below; an equity one can do the same later
without touching this class.
"""

from __future__ import annotations

import math
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.market_filter import MarketFilterConfig, evaluate_market_filter
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class VWAPPullbackStrategy(Strategy):
    name = "vwap_pullback"

    def __init__(
        self,
        ema_period: int = 20,
        pullback_pct: float = 0.3,
        default_quantity: int = 1,
        market_filter: MarketFilterConfig = MarketFilterConfig(),
        adx_period: int = 14,
        relative_volume_period: int = 20,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.ema_period = ema_period
        self.pullback_pct = pullback_pct
        self.default_quantity = default_quantity
        self.market_filter = market_filter
        self._ema_spec = IndicatorSpec.ema(ema_period)
        self._vwap_spec = IndicatorSpec.vwap()
        self._adx_spec = IndicatorSpec.adx(adx_period)
        self._relative_volume_spec = IndicatorSpec.relative_volume(relative_volume_period)
        self._stop_loss_manager = StopLossManager(stop_loss_config) if stop_loss_config is not None else None

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = {self._ema_spec, self._vwap_spec}
        if self.market_filter.min_adx is not None:
            specs.add(self._adx_spec)
        if self.market_filter.min_relative_volume is not None:
            specs.add(self._relative_volume_spec)
        if self._stop_loss_manager is not None:
            specs |= self._stop_loss_manager.required_indicators
        return specs

    def on_bar(self, snapshot: MarketSnapshot, position: Optional[OpenPosition]) -> Signal:
        candles = snapshot.candles
        if len(candles) < 2:
            return Signal.hold("not enough history yet")

        ema_value = snapshot.indicators[self._ema_spec].latest
        vwap_value = snapshot.indicators[self._vwap_spec].latest
        if math.isnan(ema_value) or math.isnan(vwap_value):
            return Signal.hold("not enough history for EMA/VWAP yet")

        latest = candles[-1]
        previous = candles[-2]

        if position is not None:
            if position.direction == "LONG" and latest.close < vwap_value:
                return Signal(SignalAction.EXIT, reason="closed back below VWAP")
            if position.direction == "SHORT" and latest.close > vwap_value:
                return Signal(SignalAction.EXIT, reason="closed back above VWAP")
            return self._trailing_stop_signal(snapshot, position)

        pullback_band = vwap_value * (self.pullback_pct / 100)

        uptrend = latest.close > vwap_value and latest.close > ema_value
        if uptrend and previous.low <= vwap_value + pullback_band and latest.close > previous.high:
            return self._entry_signal(snapshot, "LONG", "VWAP pullback + bullish breakout above the pullback bar")

        downtrend = latest.close < vwap_value and latest.close < ema_value
        if downtrend and previous.high >= vwap_value - pullback_band and latest.close < previous.low:
            return self._entry_signal(snapshot, "SHORT", "VWAP pullback + bearish breakdown below the pullback bar")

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


class FuturesVWAPPullbackStrategy(VWAPPullbackStrategy):
    """Index Futures' VWAP Pullback: relative-volume confirmation required
    by default (a pullback breakout without renewed volume is a weak
    signal on an index future). Distinct `name` keeps it scored separately
    from any future equity variant of the same pattern."""

    name = "futures_vwap_pullback"

    def __init__(self, **kwargs):
        kwargs.setdefault("market_filter", MarketFilterConfig(min_relative_volume=1.2))
        super().__init__(**kwargs)


class OptionsVWAPPullbackStrategy(VWAPPullbackStrategy):
    """Index Options' VWAP Pullback (Strategy B): same underlying-trend
    signal as the futures variant — app/options_engine.py is what turns a
    BUY into "buy an ATM/ITM CE" and a SELL into "buy an ATM/ITM PE"."""

    name = "options_vwap_pullback"

    def __init__(self, **kwargs):
        kwargs.setdefault("market_filter", MarketFilterConfig(min_relative_volume=1.2))
        super().__init__(**kwargs)
