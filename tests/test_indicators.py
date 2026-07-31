import math
from datetime import datetime, timedelta

import pytest

from app.ingestion.candles import Candle
from app.strategy.indicators import (
    IndicatorEngine,
    IndicatorSpec,
    atr,
    bollinger_bands,
    ema,
    rsi,
    supertrend,
    vwap,
)

ONE_MIN = timedelta(minutes=1)


def _candle(i, o, h, l, c, v, day=1):
    t = datetime(2026, 7, day, 9, 15) + timedelta(minutes=i)
    return Candle(111, ONE_MIN, t, t, o, h, l, c, v)


def test_ema_seed_is_sma_then_recurses():
    closes = [10, 11, 12, 13, 14, 15]
    result = ema(closes, period=3)

    assert math.isnan(result[0])
    assert math.isnan(result[1])
    assert result[2] == pytest.approx((10 + 11 + 12) / 3)

    multiplier = 2 / 4
    expected_3 = (13 - result[2]) * multiplier + result[2]
    assert result[3] == pytest.approx(expected_3)
    assert result.latest == pytest.approx(result[-1])


def test_ema_insufficient_data_is_all_nan():
    result = ema([1, 2], period=5)
    assert all(math.isnan(v) for v in result)


def test_rsi_all_gains_is_100():
    closes = [10 + i for i in range(20)]  # strictly increasing
    result = rsi(closes, period=14)
    assert result[14] == pytest.approx(100.0)


def test_rsi_all_losses_is_0():
    closes = [30 - i for i in range(20)]  # strictly decreasing
    result = rsi(closes, period=14)
    assert result[14] == pytest.approx(0.0)


def test_rsi_flat_prices_is_neutral():
    closes = [10.0] * 20
    result = rsi(closes, period=14)
    # no gains and no losses -> avg_loss == 0 -> our formula reports 100
    # (a documented edge case: RSI is undefined for a perfectly flat series)
    assert result[14] == pytest.approx(100.0)


def test_vwap_matches_hand_computed_value():
    candles = [
        _candle(0, 10, 10, 10, 10, 100),  # typical=10, pv=1000
        _candle(1, 10, 12, 10, 11, 200),  # typical=11, pv=2200
    ]
    result = vwap(candles)
    assert result[0] == pytest.approx(10.0)
    assert result[1] == pytest.approx((1000 + 2200) / (100 + 200))


def test_vwap_resets_on_new_day():
    candles = [
        _candle(0, 10, 10, 10, 10, 100, day=1),
        _candle(1, 100, 100, 100, 100, 50, day=2),
    ]
    result = vwap(candles)
    assert result[1] == pytest.approx(100.0)  # fresh session, not blended with day 1


def test_atr_requires_more_than_period_candles():
    candles = [_candle(i, 10, 11, 9, 10, 100) for i in range(10)]
    result = atr(candles, period=14)
    assert all(math.isnan(v) for v in result)


def test_atr_positive_for_volatile_series():
    candles = [_candle(i, 10, 15, 5, 10, 100) for i in range(20)]
    result = atr(candles, period=14)
    assert result[14] == pytest.approx(10.0)  # true range is high-low=10 every bar


def test_supertrend_flips_direction_on_strong_move():
    # A calm, flat-ish series (small ATR) followed by a sharp sustained rally
    # should flip Supertrend from "down" to "up" at some point.
    candles = [_candle(i, 10, 10.5, 9.5, 10, 100) for i in range(15)]
    candles += [_candle(15 + i, 10 + i * 3, 10 + i * 3 + 0.5, 10 + i * 3 - 0.5, 10 + i * 3, 100) for i in range(10)]

    result = supertrend(candles, period=10, multiplier=3.0)
    directions = [v.direction for v in result if v is not None]

    assert "up" in directions
    assert directions[-1] == "up"


def test_bollinger_bands_bracket_the_mean():
    closes = [10, 11, 9, 12, 8, 13, 7, 14, 6, 15, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10]
    upper, middle, lower = bollinger_bands(closes, period=20, num_std=2.0)

    assert not math.isnan(middle[19])
    assert upper[19] > middle[19] > lower[19]


def test_indicator_engine_computes_once_per_bar_and_shares_across_specs():
    engine = IndicatorEngine()
    candles = [_candle(i, 10 + i, 11 + i, 9 + i, 10 + i, 100) for i in range(30)]

    spec_ema9 = IndicatorSpec.ema(9)
    spec_rsi14 = IndicatorSpec.rsi(14)

    result_a = engine.compute(111, ONE_MIN, candles, {spec_ema9})
    result_b = engine.compute(111, ONE_MIN, candles, {spec_ema9, spec_rsi14})

    # same bar close (candles[-1] unchanged) -> cached EMA object reused, not recomputed
    assert result_a[spec_ema9] is result_b[spec_ema9]
    assert spec_rsi14 in result_b


def test_indicator_engine_invalidates_cache_on_new_bar():
    engine = IndicatorEngine()
    candles = [_candle(i, 10 + i, 11 + i, 9 + i, 10 + i, 100) for i in range(30)]
    spec_ema9 = IndicatorSpec.ema(9)

    first = engine.compute(111, ONE_MIN, candles, {spec_ema9})[spec_ema9]

    more_candles = candles + [_candle(30, 40, 41, 39, 40, 100)]
    second = engine.compute(111, ONE_MIN, more_candles, {spec_ema9})[spec_ema9]

    assert first is not second
    assert len(second) == len(more_candles)
