from datetime import datetime, timedelta

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition
from app.strategy.indicators import IndicatorEngine
from app.strategy.stop_loss import StopLossConfig, StopLossManager

ONE_MIN = timedelta(minutes=1)
TOKEN = 1
SYMBOL = "TEST"


def _candle(i, close, high=None, low=None, day=1, hour=9, minute=15):
    t = datetime(2026, 7, day, hour, minute) + timedelta(minutes=i)
    high = high if high is not None else close
    low = low if low is not None else close
    return Candle(TOKEN, ONE_MIN, t, t, close, high, low, close, 1000)


def _snapshot(manager: StopLossManager, candles) -> MarketSnapshot:
    engine = IndicatorEngine()
    indicators = engine.compute(TOKEN, ONE_MIN, candles, manager.required_indicators)
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, candles, indicators)


def _long(entry_time=None, stop_loss=None):
    return OpenPosition(direction="LONG", quantity=1, entry_price=100.0, stop_loss=stop_loss, entry_time=entry_time)


def _short(entry_time=None, stop_loss=None):
    return OpenPosition(direction="SHORT", quantity=1, entry_price=100.0, stop_loss=stop_loss, entry_time=entry_time)


def test_unknown_kind_raises():
    try:
        StopLossManager(StopLossConfig(kind="bogus"))
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "bogus" in str(exc)


def test_fixed_kind_never_produces_a_candidate():
    manager = StopLossManager(StopLossConfig(kind="fixed"))
    candles = [_candle(i, 100 + i) for i in range(5)]
    assert manager.required_indicators == set()

    result = manager.compute(_snapshot(manager, candles), _long(stop_loss=90.0))
    assert result is None


# --- ATR ---------------------------------------------------------------


def test_atr_long_trails_below_close_by_atr_times_multiplier():
    manager = StopLossManager(StopLossConfig(kind="atr", atr_period=3, atr_multiplier=2.0))
    candles = [_candle(i, 100 + i, high=101 + i, low=99 + i) for i in range(6)]
    snapshot = _snapshot(manager, candles)

    atr_value = snapshot.indicators[manager._atr_spec].latest
    assert atr_value == atr_value  # not NaN

    result = manager.compute(snapshot, _long())
    assert result == candles[-1].close - atr_value * 2.0


def test_atr_short_trails_above_close():
    manager = StopLossManager(StopLossConfig(kind="atr", atr_period=3, atr_multiplier=2.0))
    candles = [_candle(i, 100 - i, high=101 - i, low=99 - i) for i in range(6)]
    snapshot = _snapshot(manager, candles)

    atr_value = snapshot.indicators[manager._atr_spec].latest
    result = manager.compute(snapshot, _short())
    assert result == candles[-1].close + atr_value * 2.0


def test_atr_returns_none_before_warmup():
    manager = StopLossManager(StopLossConfig(kind="atr", atr_period=14))
    candles = [_candle(i, 100 + i) for i in range(5)]  # well short of the 14-period warmup
    result = manager.compute(_snapshot(manager, candles), _long())
    assert result is None


def test_atr_never_widens_an_existing_stop():
    manager = StopLossManager(StopLossConfig(kind="atr", atr_period=3, atr_multiplier=2.0))
    candles = [_candle(i, 100 + i, high=101 + i, low=99 + i) for i in range(6)]
    snapshot = _snapshot(manager, candles)
    atr_value = snapshot.indicators[manager._atr_spec].latest
    tight_candidate = candles[-1].close - atr_value * 2.0

    result = manager.compute(snapshot, _long(stop_loss=tight_candidate + 5))  # already tighter than the new candidate
    assert result is None


# --- Swing ---------------------------------------------------------------


def test_swing_long_uses_lowest_low_over_lookback():
    manager = StopLossManager(StopLossConfig(kind="swing", swing_lookback_bars=3))
    candles = [
        _candle(0, 100, low=95),
        _candle(1, 101, low=90),  # lowest of the last 3
        _candle(2, 102, low=98),
        _candle(3, 103, low=97),
    ]
    result = manager.compute(_snapshot(manager, candles), _long())
    assert result == 90


def test_swing_short_uses_highest_high_over_lookback():
    manager = StopLossManager(StopLossConfig(kind="swing", swing_lookback_bars=3))
    candles = [
        _candle(0, 100, high=105),
        _candle(1, 99, high=110),  # highest of the last 3
        _candle(2, 98, high=103),
        _candle(3, 97, high=102),
    ]
    result = manager.compute(_snapshot(manager, candles), _short())
    assert result == 110


# --- Supertrend ------------------------------------------------------------


def test_supertrend_candidate_matches_the_current_line():
    manager = StopLossManager(StopLossConfig(kind="supertrend", supertrend_period=3, supertrend_multiplier=2.0))
    candles = [_candle(i, 100 + i * 3, high=101 + i * 3, low=99 + i * 3) for i in range(8)]
    snapshot = _snapshot(manager, candles)

    values = snapshot.indicators[manager._supertrend_spec]
    latest = values[-1]
    assert latest is not None

    result = manager.compute(snapshot, _long(stop_loss=latest.line - 100))  # loosely below, so it should tighten to the line
    assert result == latest.line


def test_supertrend_candidate_none_before_warmup():
    manager = StopLossManager(StopLossConfig(kind="supertrend", supertrend_period=10))
    candles = [_candle(i, 100 + i) for i in range(3)]
    result = manager.compute(_snapshot(manager, candles), _long())
    assert result is None


# --- Chandelier ------------------------------------------------------------


def test_chandelier_long_uses_highest_high_since_entry_minus_atr():
    manager = StopLossManager(StopLossConfig(kind="chandelier", atr_period=3, atr_multiplier=2.0))
    candles = [_candle(i, 100 + i, high=101 + i, low=99 + i) for i in range(8)]
    entry_time = candles[2].start_time  # position opened at bar index 2 -- bars 0,1 must be excluded
    snapshot = _snapshot(manager, candles)
    atr_value = snapshot.indicators[manager._atr_spec].latest

    highest_high_since_entry = max(c.high for c in candles[2:])
    expected = highest_high_since_entry - atr_value * 2.0

    result = manager.compute(snapshot, _long(entry_time=entry_time))
    assert result == expected


def test_chandelier_short_uses_lowest_low_since_entry_plus_atr():
    manager = StopLossManager(StopLossConfig(kind="chandelier", atr_period=3, atr_multiplier=2.0))
    candles = [_candle(i, 100 - i, high=101 - i, low=99 - i) for i in range(8)]
    entry_time = candles[2].start_time
    snapshot = _snapshot(manager, candles)
    atr_value = snapshot.indicators[manager._atr_spec].latest

    lowest_low_since_entry = min(c.low for c in candles[2:])
    expected = lowest_low_since_entry + atr_value * 2.0

    result = manager.compute(snapshot, _short(entry_time=entry_time))
    assert result == expected


def test_chandelier_ignores_bars_before_entry_even_if_more_extreme():
    manager = StopLossManager(StopLossConfig(kind="chandelier", atr_period=3, atr_multiplier=2.0))
    # Bar 0 has a huge spike high that must NOT count -- entry is at bar 2.
    candles = [
        _candle(0, 100, high=500, low=99),
        _candle(1, 100, high=101, low=99),
        _candle(2, 100, high=102, low=98),
        _candle(3, 101, high=103, low=99),
        _candle(4, 102, high=104, low=100),
        _candle(5, 103, high=105, low=101),
    ]
    entry_time = candles[2].start_time
    snapshot = _snapshot(manager, candles)
    atr_value = snapshot.indicators[manager._atr_spec].latest

    result = manager.compute(snapshot, _long(entry_time=entry_time))
    assert result == 105 - atr_value * 2.0  # NOT 500 - atr*2


def test_chandelier_never_widens_on_a_pullback_high():
    manager = StopLossManager(StopLossConfig(kind="chandelier", atr_period=3, atr_multiplier=2.0))
    candles = [_candle(i, 100 + i, high=101 + i, low=99 + i) for i in range(8)]
    entry_time = candles[0].start_time
    snapshot_up = _snapshot(manager, candles)
    trailed = manager.compute(snapshot_up, _long(entry_time=entry_time))
    assert trailed is not None

    # Next bar pulls back sharply -- the new raw candidate would be LOWER,
    # but the highest-high-since-entry (and thus the stop) must not retreat.
    pulled_back = candles + [_candle(8, 90, high=91, low=85)]
    snapshot_down = _snapshot(manager, pulled_back)
    result = manager.compute(snapshot_down, _long(entry_time=entry_time, stop_loss=trailed))
    assert result is None  # unchanged -- never widens


def test_chandelier_returns_none_without_entry_time():
    manager = StopLossManager(StopLossConfig(kind="chandelier", atr_period=3))
    candles = [_candle(i, 100 + i, high=101 + i, low=99 + i) for i in range(8)]
    result = manager.compute(_snapshot(manager, candles), _long(entry_time=None))
    assert result is None


def test_chandelier_returns_none_before_atr_warmup():
    manager = StopLossManager(StopLossConfig(kind="chandelier", atr_period=14))
    candles = [_candle(i, 100 + i, high=101 + i, low=99 + i) for i in range(5)]
    result = manager.compute(_snapshot(manager, candles), _long(entry_time=candles[0].start_time))
    assert result is None
