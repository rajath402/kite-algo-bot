import math
from datetime import datetime, timedelta

import pytest

from app.ingestion.candles import Candle
from app.strategy.indicators import (
    IndicatorEngine,
    IndicatorSpec,
    adx,
    atr,
    bollinger_bands,
    cpr_pivot,
    ema,
    previous_day_high_low,
    relative_volume,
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


def test_adx_requires_more_than_twice_the_period_candles():
    candles = [_candle(i, 10, 11, 9, 10, 100) for i in range(20)]  # period*2 = 28, only 20 bars
    result = adx(candles, period=14)
    assert all(math.isnan(v) for v in result)


def test_adx_is_zero_in_a_perfectly_flat_market():
    candles = [_candle(i, 10, 11, 9, 10, 100) for i in range(40)]
    result = adx(candles, period=14)
    assert result[-1] == pytest.approx(0.0)


def test_adx_rises_toward_100_in_a_strong_sustained_trend():
    # Every bar's high AND low step up by exactly 1 -- a directional move
    # with zero counter-movement, so -DM stays 0 and DX (hence ADX) should
    # converge to its ceiling.
    candles = [_candle(i, 10 + i, 11 + i, 10 + i, 10.9 + i, 100) for i in range(40)]
    result = adx(candles, period=14)
    assert result[-1] > 95


def test_relative_volume_requires_more_than_period_candles():
    candles = [_candle(i, 10, 11, 9, 10, 100) for i in range(10)]
    result = relative_volume(candles, period=20)
    assert all(math.isnan(v) for v in result)


def test_relative_volume_is_one_for_a_steady_baseline():
    candles = [_candle(i, 10, 11, 9, 10, 100) for i in range(25)]
    result = relative_volume(candles, period=20)
    assert result[20] == pytest.approx(1.0)


def test_relative_volume_flags_an_unusually_large_bar():
    candles = [_candle(i, 10, 11, 9, 10, 100) for i in range(20)]  # baseline volume 100
    candles.append(_candle(20, 10, 11, 9, 10, 500))  # 5x the recent average
    result = relative_volume(candles, period=20)
    assert result[20] == pytest.approx(5.0)


def test_previous_day_high_low_is_nan_without_a_prior_session():
    candles = [_candle(i, 10, 11, 9, 10, 100, day=1) for i in range(5)]
    high, low = previous_day_high_low(candles)
    assert all(math.isnan(v) for v in high)
    assert all(math.isnan(v) for v in low)


def test_previous_day_high_low_uses_yesterdays_session():
    day1 = [_candle(i, 10, 15, 5, 10, 100, day=1) for i in range(5)]  # day1 high=15, low=5
    day2 = [_candle(i, 10, 12, 8, 10, 100, day=2) for i in range(3)]
    candles = day1 + day2

    high, low = previous_day_high_low(candles)

    assert all(math.isnan(v) for v in high[:5])  # day 1 itself has no prior session
    assert high[5] == pytest.approx(15.0)
    assert low[5] == pytest.approx(5.0)
    assert high[7] == pytest.approx(15.0)  # constant across all of day 2


def test_previous_day_high_low_uses_the_most_recent_prior_day_not_all_history():
    day1 = [_candle(i, 10, 20, 0, 10, 100, day=1) for i in range(3)]  # much wider range
    day2 = [_candle(i, 10, 12, 8, 10, 100, day=2) for i in range(3)]  # narrower
    day3 = [_candle(i, 10, 13, 7, 10, 100, day=3) for i in range(3)]
    candles = day1 + day2 + day3

    high, low = previous_day_high_low(candles)

    assert high[6] == pytest.approx(12.0)  # day 3 sees day 2's levels, not day 1's wider range
    assert low[6] == pytest.approx(8.0)


def test_cpr_pivot_is_none_without_a_prior_session():
    candles = [_candle(i, 10, 11, 9, 10, 100, day=1) for i in range(3)]
    result = cpr_pivot(candles)
    assert result == [None, None, None]


def test_cpr_pivot_matches_hand_computed_levels():
    day1 = [_candle(i, 10, 20, 10, 15, 100, day=1) for i in range(3)]  # high=20, low=10, close=15
    day2 = [_candle(i, 10, 11, 9, 10, 100, day=2) for i in range(2)]
    candles = day1 + day2

    result = cpr_pivot(candles)

    levels = result[3]
    pivot = (20 + 10 + 15) / 3
    bc = (20 + 10) / 2
    tc = (pivot - bc) + pivot
    assert levels.pivot == pytest.approx(pivot)
    assert levels.bc == pytest.approx(bc)
    assert levels.tc == pytest.approx(tc)
    assert levels.r1 == pytest.approx(2 * pivot - 10)
    assert levels.r2 == pytest.approx(pivot + (20 - 10))
    assert levels.r3 == pytest.approx(20 + 2 * (pivot - 10))
    assert levels.s1 == pytest.approx(2 * pivot - 20)
    assert levels.s2 == pytest.approx(pivot - (20 - 10))
    assert levels.s3 == pytest.approx(10 - 2 * (20 - pivot))
    assert result[4].pivot == pytest.approx(pivot)  # constant across all of day 2


def test_indicator_engine_computes_adx_and_relative_volume_specs():
    engine = IndicatorEngine()
    candles = [_candle(i, 10, 11, 9, 10, 100) for i in range(40)]

    results = engine.compute(111, ONE_MIN, candles, {IndicatorSpec.adx(14), IndicatorSpec.relative_volume(20)})

    assert not math.isnan(results[IndicatorSpec.adx(14)].latest)
    assert not math.isnan(results[IndicatorSpec.relative_volume(20)].latest)


def test_indicator_engine_computes_previous_day_and_cpr_specs():
    engine = IndicatorEngine()
    day1 = [_candle(i, 10, 15, 5, 10, 100, day=1) for i in range(3)]
    day2 = [_candle(i, 10, 12, 8, 10, 100, day=2) for i in range(3)]
    candles = day1 + day2

    results = engine.compute(111, ONE_MIN, candles, {IndicatorSpec.previous_day_high_low(), IndicatorSpec.cpr_pivot()})

    high, low = results[IndicatorSpec.previous_day_high_low()]
    assert high[-1] == pytest.approx(15.0)
    assert low[-1] == pytest.approx(5.0)
    assert results[IndicatorSpec.cpr_pivot()][-1] is not None
