"""Indicator math + the shared Indicator Engine.

Every function here is pure: candles in, a Series out. The Indicator Engine
is the only stateful piece — it caches each (instrument, timeframe, spec)
result per bar-close, so N strategies asking for the same EMA(9) on the same
bar only pay for one computation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta

from app.ingestion.candles import Candle


class Series(list):
    """A float list aligned 1:1 with the candles it was computed from.
    float('nan') marks indices where there wasn't enough history yet.
    """

    @property
    def latest(self) -> float:
        return self[-1] if self else float("nan")

    def prev(self, back: int = 1) -> float:
        index = -1 - back
        if len(self) < -index:
            return float("nan")
        return self[index]


def ema(closes: list[float], period: int) -> Series:
    result = Series([float("nan")] * len(closes))
    if len(closes) < period:
        return result

    seed = sum(closes[:period]) / period
    result[period - 1] = seed
    multiplier = 2 / (period + 1)
    value = seed
    for i in range(period, len(closes)):
        value = (closes[i] - value) * multiplier + value
        result[i] = value
    return result


def rsi(closes: list[float], period: int = 14) -> Series:
    result = Series([float("nan")] * len(closes))
    if len(closes) <= period:
        return result

    gains = losses = 0.0
    for i in range(1, period + 1):
        change = closes[i] - closes[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain = gains / period
    avg_loss = losses / period
    result[period] = _rsi_from_averages(avg_gain, avg_loss)

    for i in range(period + 1, len(closes)):
        change = closes[i] - closes[i - 1]
        gain = max(change, 0.0)
        loss = max(-change, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        result[i] = _rsi_from_averages(avg_gain, avg_loss)
    return result


def _rsi_from_averages(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def vwap(candles: list[Candle]) -> Series:
    """Session VWAP — resets whenever the calendar date changes."""
    result = Series([float("nan")] * len(candles))
    cumulative_pv = 0.0
    cumulative_volume = 0
    current_day = None

    for i, candle in enumerate(candles):
        day = candle.start_time.date()
        if day != current_day:
            current_day = day
            cumulative_pv = 0.0
            cumulative_volume = 0

        typical_price = (candle.high + candle.low + candle.close) / 3
        cumulative_pv += typical_price * candle.volume
        cumulative_volume += candle.volume

        result[i] = cumulative_pv / cumulative_volume if cumulative_volume > 0 else candle.close
    return result


def atr(candles: list[Candle], period: int = 14) -> Series:
    result = Series([float("nan")] * len(candles))
    if len(candles) <= period:
        return result

    true_ranges = [0.0] * len(candles)
    for i in range(1, len(candles)):
        high, low, prev_close = candles[i].high, candles[i].low, candles[i - 1].close
        true_ranges[i] = max(high - low, abs(high - prev_close), abs(low - prev_close))

    seed = sum(true_ranges[1 : period + 1]) / period
    result[period] = seed
    value = seed
    for i in range(period + 1, len(candles)):
        value = (value * (period - 1) + true_ranges[i]) / period
        result[i] = value
    return result


@dataclass
class SupertrendValue:
    line: float
    direction: str  # "up" | "down"


def supertrend(candles: list[Candle], period: int = 10, multiplier: float = 3.0) -> list[SupertrendValue | None]:
    atr_series = atr(candles, period)
    result: list[SupertrendValue | None] = [None] * len(candles)

    direction = "up"
    final_upper = final_lower = None

    for i, candle in enumerate(candles):
        if math.isnan(atr_series[i]):
            continue

        hl2 = (candle.high + candle.low) / 2
        basic_upper = hl2 + multiplier * atr_series[i]
        basic_lower = hl2 - multiplier * atr_series[i]

        if final_upper is None:
            final_upper, final_lower = basic_upper, basic_lower
        else:
            prev_close = candles[i - 1].close
            final_upper = basic_upper if basic_upper < final_upper or prev_close > final_upper else final_upper
            final_lower = basic_lower if basic_lower > final_lower or prev_close < final_lower else final_lower

        if candle.close > final_upper:
            direction = "up"
        elif candle.close < final_lower:
            direction = "down"

        line = final_lower if direction == "up" else final_upper
        result[i] = SupertrendValue(line=line, direction=direction)

    return result


def bollinger_bands(closes: list[float], period: int = 20, num_std: float = 2.0):
    upper, middle, lower = Series([float("nan")] * len(closes)), Series([float("nan")] * len(closes)), Series(
        [float("nan")] * len(closes)
    )
    for i in range(period - 1, len(closes)):
        window = closes[i - period + 1 : i + 1]
        mean = sum(window) / period
        variance = sum((x - mean) ** 2 for x in window) / period
        std = math.sqrt(variance)
        middle[i] = mean
        upper[i] = mean + num_std * std
        lower[i] = mean - num_std * std
    return upper, middle, lower


@dataclass(frozen=True)
class IndicatorSpec:
    name: str  # "EMA" | "RSI" | "VWAP" | "ATR" | "SUPERTREND" | "BOLLINGER"
    params: tuple = ()

    @staticmethod
    def ema(period: int) -> "IndicatorSpec":
        return IndicatorSpec("EMA", (period,))

    @staticmethod
    def rsi(period: int = 14) -> "IndicatorSpec":
        return IndicatorSpec("RSI", (period,))

    @staticmethod
    def vwap() -> "IndicatorSpec":
        return IndicatorSpec("VWAP", ())

    @staticmethod
    def atr(period: int = 14) -> "IndicatorSpec":
        return IndicatorSpec("ATR", (period,))

    @staticmethod
    def supertrend(period: int = 10, multiplier: float = 3.0) -> "IndicatorSpec":
        return IndicatorSpec("SUPERTREND", (period, multiplier))

    @staticmethod
    def bollinger(period: int = 20, num_std: float = 2.0) -> "IndicatorSpec":
        return IndicatorSpec("BOLLINGER", (period, num_std))


class IndicatorEngine:
    """Computes each unique (instrument, timeframe, spec) exactly once per
    bar close, regardless of how many strategies ask for it.
    """

    def __init__(self):
        self._cache: dict[tuple, dict[IndicatorSpec, object]] = {}

    def compute(
        self,
        instrument_token: int,
        timeframe: timedelta,
        candles: list[Candle],
        specs: set[IndicatorSpec],
    ) -> dict[IndicatorSpec, object]:
        if not candles:
            return {spec: None for spec in specs}

        bar_key = (instrument_token, timeframe, candles[-1].start_time)
        cached = self._cache.get(bar_key)
        if cached is None:
            cached = {}
            self._cache[bar_key] = cached
            # a new bar closed — drop older cache entries for this instrument/timeframe
            stale_keys = [
                key
                for key in self._cache
                if key[:2] == (instrument_token, timeframe) and key != bar_key
            ]
            for key in stale_keys:
                del self._cache[key]

        results = {}
        for spec in specs:
            if spec not in cached:
                cached[spec] = self._compute_one(spec, candles)
            results[spec] = cached[spec]
        return results

    @staticmethod
    def _compute_one(spec: IndicatorSpec, candles: list[Candle]):
        closes = [c.close for c in candles]
        if spec.name == "EMA":
            (period,) = spec.params
            return ema(closes, period)
        if spec.name == "RSI":
            (period,) = spec.params
            return rsi(closes, period)
        if spec.name == "VWAP":
            return vwap(candles)
        if spec.name == "ATR":
            (period,) = spec.params
            return atr(candles, period)
        if spec.name == "SUPERTREND":
            period, multiplier = spec.params
            return supertrend(candles, period, multiplier)
        if spec.name == "BOLLINGER":
            period, num_std = spec.params
            return bollinger_bands(closes, period, num_std)
        raise ValueError(f"Unknown indicator spec: {spec}")
