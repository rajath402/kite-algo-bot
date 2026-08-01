from datetime import datetime, timedelta

from app.ingestion.candles import Candle
from app.selection.screener import LiquidityVolatilityThresholds, compute_atr_pct, compute_avg_volume, passes_filter

DAY = timedelta(days=1)


def _daily_candle(day_index, open_, high, low, close, volume):
    start = datetime(2026, 1, 1) + timedelta(days=day_index)
    return Candle(
        instrument_token=1,
        timeframe=DAY,
        start_time=start,
        end_time=start + DAY,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def test_compute_avg_volume_averages_only_the_lookback_window():
    candles = [_daily_candle(i, 100, 105, 95, 100, volume=1000 * (i + 1)) for i in range(10)]
    # last 5 volumes: 6000,7000,8000,9000,10000 -> avg 8000
    assert compute_avg_volume(candles, lookback_days=5) == 8000


def test_compute_avg_volume_empty_candles_is_zero():
    assert compute_avg_volume([], lookback_days=20) == 0.0


def test_compute_avg_volume_zero_lookback_uses_all_candles():
    candles = [_daily_candle(i, 100, 105, 95, 100, volume=100) for i in range(3)]
    assert compute_avg_volume(candles, lookback_days=0) == 100


def test_compute_atr_pct_too_few_candles_is_zero():
    candles = [_daily_candle(i, 100, 102, 98, 100, volume=1000) for i in range(5)]
    assert compute_atr_pct(candles, atr_period=14) == 0.0


def test_compute_atr_pct_flat_candles_is_zero_not_nan():
    candles = [_daily_candle(i, 100, 100, 100, 100, volume=1000) for i in range(20)]
    assert compute_atr_pct(candles, atr_period=14) == 0.0


def test_compute_atr_pct_positive_for_volatile_candles():
    candles = [_daily_candle(i, 100, 105, 95, 100, volume=1000) for i in range(20)]
    assert compute_atr_pct(candles, atr_period=14) > 0


def test_passes_filter_requires_both_thresholds():
    thresholds = LiquidityVolatilityThresholds(min_avg_volume=500_000, min_atr_pct=1.0)
    assert passes_filter(600_000, 1.5, thresholds) is True
    assert passes_filter(400_000, 1.5, thresholds) is False  # liquidity fails
    assert passes_filter(600_000, 0.5, thresholds) is False  # volatility fails
    assert passes_filter(400_000, 0.5, thresholds) is False  # both fail
