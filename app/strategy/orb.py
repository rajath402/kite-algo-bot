"""Opening Range Breakout (ORB) — trades a break of the first N minutes'
high/low of the trading session. Simple, session-scoped, intuitive: the
core trigger needs no indicators, just the day's own early range.

Stop-loss is set at the opposite side of the opening range, and target uses
a 1:1 reward-to-risk multiple of the range width — a conservative, easy-to-
explain default a beginner can reason about and later tune.

market_filter (default: everything disabled, reproducing the original
behavior exactly) lets a breakout additionally require trend strength
(ADX), volume confirmation (relative volume), and/or a volatility floor
(ATR%) before firing — the "volume/ATR/trend confirmation" the Index
Futures module's ORB variant needs, without duplicating this class: see
FuturesOpeningRangeBreakoutStrategy below, which only overrides `name` and
supplies a configured market_filter.
"""

from __future__ import annotations

import math
from datetime import datetime, time, timedelta
from typing import Optional

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition, Signal, SignalAction, Strategy
from app.strategy.indicators import IndicatorSpec
from app.strategy.market_filter import MarketFilterConfig, evaluate_market_filter
from app.strategy.stop_loss import StopLossConfig, StopLossManager


class OpeningRangeBreakoutStrategy(Strategy):
    name = "orb"

    def __init__(
        self,
        opening_range_minutes: int = 15,
        market_open: time = time(9, 15),
        default_quantity: int = 1,
        market_filter: MarketFilterConfig = MarketFilterConfig(),
        adx_period: int = 14,
        relative_volume_period: int = 20,
        atr_period: int = 14,
        stop_loss_config: Optional[StopLossConfig] = None,
    ):
        self.opening_range_minutes = opening_range_minutes
        self.market_open = market_open
        self.default_quantity = default_quantity
        self.market_filter = market_filter
        self._adx_spec = IndicatorSpec.adx(adx_period)
        self._relative_volume_spec = IndicatorSpec.relative_volume(relative_volume_period)
        self._atr_spec = IndicatorSpec.atr(atr_period)
        self._stop_loss_manager = StopLossManager(stop_loss_config) if stop_loss_config is not None else None

    @property
    def required_indicators(self) -> set[IndicatorSpec]:
        specs = set()
        if self.market_filter.min_adx is not None:
            specs.add(self._adx_spec)
        if self.market_filter.min_relative_volume is not None:
            specs.add(self._relative_volume_spec)
        if self.market_filter.min_atr_pct is not None:
            specs.add(self._atr_spec)
        if self._stop_loss_manager is not None:
            specs |= self._stop_loss_manager.required_indicators
        return specs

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
            if self._stop_loss_manager is not None:
                new_stop = self._stop_loss_manager.compute(snapshot, position)
                if new_stop is not None:
                    return Signal(SignalAction.HOLD, stop_loss=new_stop, reason=f"trailing stop ({self._stop_loss_manager.config.kind})")
            return Signal.hold()

        range_width = range_high - range_low
        if latest.close > range_high:
            filter_result = self._check_market_filter(snapshot, "LONG")
            if not filter_result.passed:
                return Signal.hold(filter_result.reason)
            return Signal(
                SignalAction.BUY,
                quantity=self.default_quantity,
                stop_loss=range_low,
                target=latest.close + range_width,
                reason=f"broke above opening range high {range_high}",
            )
        if latest.close < range_low:
            filter_result = self._check_market_filter(snapshot, "SHORT")
            if not filter_result.passed:
                return Signal.hold(filter_result.reason)
            return Signal(
                SignalAction.SELL,
                quantity=self.default_quantity,
                stop_loss=range_high,
                target=latest.close - range_width,
                reason=f"broke below opening range low {range_low}",
            )
        return Signal.hold()

    def _check_market_filter(self, snapshot: MarketSnapshot, direction: str):
        indicators = snapshot.indicators
        close = snapshot.latest_candle.close
        adx_value = indicators[self._adx_spec].latest if self._adx_spec in indicators else None
        relative_volume_value = (
            indicators[self._relative_volume_spec].latest if self._relative_volume_spec in indicators else None
        )
        atr_pct_value = None
        if self._atr_spec in indicators:
            atr_latest = indicators[self._atr_spec].latest
            atr_pct_value = (atr_latest / close * 100) if close > 0 and not math.isnan(atr_latest) else float("nan")
        return evaluate_market_filter(
            self.market_filter,
            direction,
            close,
            adx=adx_value,
            relative_volume=relative_volume_value,
            atr_pct=atr_pct_value,
        )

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


class FuturesOpeningRangeBreakoutStrategy(OpeningRangeBreakoutStrategy):
    """Index Futures' ORB: the same breakout trigger, with trend-strength
    (ADX), volume, and volatility confirmation required by default — the
    "breakout with volume/ATR/trend confirmation" this module's spec asks
    for. A distinct `name` keeps its trades/adaptive-scoring bucketed
    separately from equity's plain "orb", even though they share every
    line of decision logic."""

    name = "futures_orb"

    def __init__(self, **kwargs):
        kwargs.setdefault(
            "market_filter", MarketFilterConfig(min_adx=20, min_relative_volume=1.2, min_atr_pct=0.15)
        )
        super().__init__(**kwargs)


class OptionsOpeningRangeBreakoutStrategy(OpeningRangeBreakoutStrategy):
    """Index Options' ORB (Strategy A): fires on the SAME underlying
    breakout as the futures variant — the caller (app/options_engine.py)
    is what turns a BUY into "buy an ATM/ITM CE" and a SELL into "buy an
    ATM/ITM PE" rather than trading the underlying directly. Distinct
    `name` keeps it scored separately."""

    name = "options_orb"

    def __init__(self, **kwargs):
        kwargs.setdefault(
            "market_filter", MarketFilterConfig(min_adx=20, min_relative_volume=1.2, min_atr_pct=0.15)
        )
        super().__init__(**kwargs)
