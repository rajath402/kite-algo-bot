"""Supertrend — a single ATR-based line that flips between sitting below
price (uptrend, acts as a buy signal + trailing reference) and above price
(downtrend, sell signal). Popular for its simplicity: one line to watch,
and the flip itself is both the entry and exit signal.

While a position is open and hasn't flipped, its stop_loss actually trails
the current Supertrend line bar-to-bar instead of staying frozen at the
entry bar's value — the line moving in the trade's favor is Supertrend's
whole premise, so a static post-entry stop was leaving real protection/
profit-lock-in on the table. This now goes through the shared
StopLossManager (app/strategy/stop_loss.py) rather than computing the
trailed value inline — stop_loss_config defaults to a "supertrend" kind
built from this strategy's OWN period/multiplier, reproducing the exact
prior behavior, but a caller can pass a different StopLossConfig (e.g.
kind="chandelier") to make this same Supertrend *signal* trail some other
way instead.

trend_ema_period and market_filter (both default to disabled, reproducing
the original behavior exactly) let a flip additionally require price to be
on the trend-confirming side of an EMA and/or a minimum ADX before firing
— the "indicators: Supertrend, EMA, ADX" the Index Futures module's trend-
following variant needs, without duplicating this class: see
FuturesSupertrendTrendStrategy below, which only overrides `name` and
supplies the extra confirmation.
"""

from __future__ import annotations

import math
from typing import Optional

from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.market_filter import MarketFilterConfig, evaluate_market_filter
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class SupertrendStrategy(Strategy):
    name = "supertrend"

    def __init__(
        self,
        period: int = 10,
        multiplier: float = 3.0,
        default_quantity: int = 1,
        trend_ema_period: Optional[int] = None,
        market_filter: MarketFilterConfig = MarketFilterConfig(),
        adx_period: int = 14,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.period = period
        self.multiplier = multiplier
        self.default_quantity = default_quantity
        self.trend_ema_period = trend_ema_period
        self.market_filter = market_filter
        self._spec = IndicatorSpec.supertrend(period, multiplier)
        self._trend_ema_spec = IndicatorSpec.ema(trend_ema_period) if trend_ema_period is not None else None
        self._adx_spec = IndicatorSpec.adx(adx_period)
        if stop_loss_config is None:
            stop_loss_config = StopLossConfig(kind="supertrend", supertrend_period=period, supertrend_multiplier=multiplier)
        self._stop_loss_manager = StopLossManager(stop_loss_config)

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = {self._spec}
        if self._trend_ema_spec is not None:
            specs.add(self._trend_ema_spec)
        if self.market_filter.min_adx is not None:
            specs.add(self._adx_spec)
        specs |= self._stop_loss_manager.required_indicators
        return specs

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

            trailed_stop = self._stop_loss_manager.compute(snapshot, position)
            if trailed_stop is not None:
                return Signal(SignalAction.HOLD, stop_loss=trailed_stop, reason=f"trailing stop ({self._stop_loss_manager.config.kind})")
            return Signal.hold()

        flipped_up = previous.direction == "down" and latest.direction == "up"
        flipped_down = previous.direction == "up" and latest.direction == "down"

        if flipped_up:
            reason = self._confirmation_failure(snapshot, "LONG")
            if reason:
                return Signal.hold(reason)
            return Signal(
                SignalAction.BUY,
                quantity=self.default_quantity,
                stop_loss=latest.line,
                reason="Supertrend flipped up",
            )
        if flipped_down:
            reason = self._confirmation_failure(snapshot, "SHORT")
            if reason:
                return Signal.hold(reason)
            return Signal(
                SignalAction.SELL,
                quantity=self.default_quantity,
                stop_loss=latest.line,
                reason="Supertrend flipped down",
            )
        return Signal.hold()

    def _confirmation_failure(self, snapshot: MarketSnapshot, direction: str) -> Optional[str]:
        close = snapshot.latest_candle.close

        if self._trend_ema_spec is not None:
            ema_value = snapshot.indicators[self._trend_ema_spec].latest
            if math.isnan(ema_value):
                return "trend EMA not available yet"
            if direction == "LONG" and close <= ema_value:
                return f"price {close} not above trend EMA {ema_value:.2f}"
            if direction == "SHORT" and close >= ema_value:
                return f"price {close} not below trend EMA {ema_value:.2f}"

        indicators = snapshot.indicators
        adx_value = indicators[self._adx_spec].latest if self._adx_spec in indicators else None
        result = evaluate_market_filter(self.market_filter, direction, close, adx=adx_value)
        return None if result.passed else result.reason


class FuturesSupertrendTrendStrategy(SupertrendStrategy):
    """Index Futures' trend-following variant: a Supertrend flip only
    fires with the trend EMA and ADX confirming, exactly the "Supertrend,
    EMA, ADX" combination the module's spec asks for. Distinct `name`
    keeps it scored separately from equity's plain "supertrend"."""

    name = "futures_supertrend_trend"

    def __init__(self, **kwargs):
        kwargs.setdefault("trend_ema_period", 20)
        kwargs.setdefault("market_filter", MarketFilterConfig(min_adx=20))
        super().__init__(**kwargs)


class OptionsTrendFollowingStrategy(SupertrendStrategy):
    """Index Options' Trend Following (Strategy D): same "Supertrend, EMA,
    ADX" combination as the futures variant, fired on the underlying —
    app/options_engine.py is what turns a BUY into "buy an ATM/ITM CE" and
    a SELL into "buy an ATM/ITM PE"."""

    name = "options_trend_following"

    def __init__(self, **kwargs):
        kwargs.setdefault("trend_ema_period", 20)
        kwargs.setdefault("market_filter", MarketFilterConfig(min_adx=20))
        super().__init__(**kwargs)


class EquityTrendFollowingStrategy(SupertrendStrategy):
    """Equity Intraday's Trend Following: the same "Supertrend, EMA, ADX"
    combination as the futures/options variants. Kept as its own name
    rather than changing plain "supertrend"'s defaults, since that name
    already has its own (permissive, unconfirmed-flip) behavior in use."""

    name = "equity_trend_following"

    def __init__(self, **kwargs):
        kwargs.setdefault("trend_ema_period", 20)
        kwargs.setdefault("market_filter", MarketFilterConfig(min_adx=20))
        super().__init__(**kwargs)
