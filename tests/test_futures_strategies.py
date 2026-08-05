from datetime import datetime, time, timedelta

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition, SignalAction
from app.strategy.ema_alignment import EMAAlignmentStrategy
from app.strategy.indicators import IndicatorEngine, SupertrendValue
from app.strategy.market_filter import MarketFilterConfig
from app.strategy.momentum_breakout import MomentumBreakoutStrategy
from app.strategy.orb import FuturesOpeningRangeBreakoutStrategy
from app.strategy.supertrend import FuturesSupertrendTrendStrategy
from app.strategy.vwap_pullback import VWAPPullbackStrategy

ONE_MIN = timedelta(minutes=1)
TOKEN = 111
SYMBOL = "TESTFUT"


def _candle(i, close, day=1, high=None, low=None, volume=1000, start_hour=9, start_minute=15):
    t = datetime(2026, 7, day, start_hour, start_minute) + timedelta(minutes=i)
    high = high if high is not None else close
    low = low if low is not None else close
    return Candle(TOKEN, ONE_MIN, t, t, close, high, low, close, volume)


def _snapshot_for(strategy, candles):
    engine = IndicatorEngine()
    indicators = engine.compute(TOKEN, ONE_MIN, candles, strategy.required_indicators)
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, candles, indicators)


def _orb_opening_candles(high, low, minutes=15, volume=1000):
    mid = (high + low) / 2
    candles = [_candle(i, mid, high=mid, low=mid, volume=volume) for i in range(minutes)]
    candles[0].high = high
    candles[0].low = low
    return candles


# --- FuturesOpeningRangeBreakoutStrategy --------------------------------


def test_futures_orb_blocks_breakout_without_relative_volume_confirmation():
    strategy = FuturesOpeningRangeBreakoutStrategy(
        market_filter=MarketFilterConfig(min_relative_volume=1.5), opening_range_minutes=15
    )
    opening = _orb_opening_candles(high=105, low=95)  # volume=1000 throughout
    breakout = _candle(15, close=107, high=107, low=106, volume=1000)  # same as baseline -> ~1.0x, below 1.5x

    signal = strategy.on_bar(_snapshot_for(strategy, opening + [breakout]), None)
    assert signal.action == SignalAction.HOLD


def test_futures_orb_fires_breakout_with_relative_volume_confirmation():
    strategy = FuturesOpeningRangeBreakoutStrategy(
        market_filter=MarketFilterConfig(min_relative_volume=1.5),
        opening_range_minutes=15,
        relative_volume_period=10,  # only 16 candles total (15 opening + breakout) -- default period=20 would stay NaN
    )
    opening = _orb_opening_candles(high=105, low=95)
    breakout = _candle(15, close=107, high=107, low=106, volume=2000)  # 2x baseline -> clears 1.5x

    signal = strategy.on_bar(_snapshot_for(strategy, opening + [breakout]), None)
    assert signal.action == SignalAction.BUY
    assert signal.stop_loss == 95


def test_futures_orb_default_filter_blocks_when_adx_not_yet_available():
    # Default market_filter requires ADX >= 20, which needs > 2*adx_period(14) = 28
    # candles to even produce a value -- with only 16 (15 opening + breakout), it's
    # still NaN, so the filter must reject regardless of the breakout itself.
    strategy = FuturesOpeningRangeBreakoutStrategy(opening_range_minutes=15)
    opening = _orb_opening_candles(high=105, low=95)
    breakout = _candle(15, close=107, high=107, low=106, volume=5000)

    signal = strategy.on_bar(_snapshot_for(strategy, opening + [breakout]), None)
    assert signal.action == SignalAction.HOLD


# --- FuturesSupertrendTrendStrategy --------------------------------------


def _supertrend_snapshot(strategy, values, ema_value=None, adx_value=None, close=None, high=None, low=None):
    from app.strategy.indicators import Series

    close = close if close is not None else values[-1].line + 1
    candles = [_candle(i, close) for i in range(len(values))]
    if high is not None:
        candles[-1].high = high
    if low is not None:
        candles[-1].low = low

    indicators = {strategy._spec: values}
    if strategy._trend_ema_spec is not None:
        indicators[strategy._trend_ema_spec] = Series([ema_value if ema_value is not None else float("nan")])
    indicators[strategy._adx_spec] = Series([adx_value if adx_value is not None else float("nan")])
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, candles, indicators)


def test_futures_supertrend_blocks_flip_without_ema_and_adx_confirmation():
    strategy = FuturesSupertrendTrendStrategy(period=10, multiplier=3.0)
    values = [SupertrendValue(line=95.0, direction="down"), SupertrendValue(line=97.0, direction="up")]

    # No EMA/ADX values supplied (NaN) -> confirmation must fail even though Supertrend flipped up.
    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), None)
    assert signal.action == SignalAction.HOLD


def test_futures_supertrend_fires_flip_when_ema_and_adx_confirm():
    strategy = FuturesSupertrendTrendStrategy(period=10, multiplier=3.0, default_quantity=4)
    values = [SupertrendValue(line=95.0, direction="down"), SupertrendValue(line=97.0, direction="up")]

    signal = strategy.on_bar(
        _supertrend_snapshot(strategy, values, ema_value=90.0, adx_value=25.0, close=100.0), None
    )
    assert signal.action == SignalAction.BUY
    assert signal.quantity == 4


def test_futures_supertrend_blocks_when_price_is_on_the_wrong_side_of_trend_ema():
    strategy = FuturesSupertrendTrendStrategy(period=10, multiplier=3.0)
    values = [SupertrendValue(line=95.0, direction="down"), SupertrendValue(line=97.0, direction="up")]

    # ADX confirms, but price (100) is BELOW the trend EMA (110) -- not a confirmed uptrend.
    signal = strategy.on_bar(
        _supertrend_snapshot(strategy, values, ema_value=110.0, adx_value=25.0, close=100.0), None
    )
    assert signal.action == SignalAction.HOLD


# --- VWAPPullbackStrategy -------------------------------------------------


def test_vwap_pullback_buys_on_bullish_pullback_and_breakout():
    strategy = VWAPPullbackStrategy(ema_period=3, pullback_pct=50, default_quantity=2)
    candles = [_candle(i, 100 + i * 2) for i in range(6)]  # rising: 100,102,...,110
    candles.append(_candle(6, close=108, high=109, low=95))  # pullback bar, low well below vwap
    candles.append(_candle(7, close=111, high=112, low=110))  # breaks back above the pullback bar's high

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.BUY
    assert signal.quantity == 2


def test_vwap_pullback_requires_the_pullback_to_actually_reach_vwap():
    strategy = VWAPPullbackStrategy(ema_period=3, pullback_pct=0, default_quantity=1)
    candles = [_candle(i, 100 + i * 2) for i in range(6)]
    candles.append(_candle(6, close=108, high=109, low=107))  # low stays well above vwap -- no real pullback
    candles.append(_candle(7, close=111, high=112, low=110))

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.HOLD


def test_vwap_pullback_exits_long_when_price_closes_below_vwap():
    strategy = VWAPPullbackStrategy(ema_period=3)
    candles = [_candle(i, 100 + i) for i in range(5)]
    vwap_value = _snapshot_for(strategy, candles).indicators[strategy._vwap_spec].latest

    position = OpenPosition(direction="LONG", quantity=1, entry_price=104)
    candles.append(_candle(5, close=vwap_value - 1))

    signal = strategy.on_bar(_snapshot_for(strategy, candles), position)
    assert signal.action == SignalAction.EXIT


def test_vwap_pullback_holds_with_insufficient_history():
    strategy = VWAPPullbackStrategy(ema_period=20)
    candles = [_candle(i, 100 + i) for i in range(5)]
    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.HOLD


# --- EMAAlignmentStrategy --------------------------------------------------


def test_ema_alignment_buys_when_stacked_bullish():
    strategy = EMAAlignmentStrategy(
        fast_period=2, mid_period=3, slow_period=4, default_quantity=1, market_filter=MarketFilterConfig()
    )
    closes = [100, 101, 103, 106, 110, 115, 121]
    candles = [_candle(i, c) for i, c in enumerate(closes)]

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.BUY


def test_ema_alignment_holds_when_flat_and_unaligned():
    strategy = EMAAlignmentStrategy(fast_period=2, mid_period=3, slow_period=4, market_filter=MarketFilterConfig())
    candles = [_candle(i, 100) for i in range(7)]

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.HOLD


def test_ema_alignment_exits_long_when_alignment_breaks():
    strategy = EMAAlignmentStrategy(fast_period=2, mid_period=3, slow_period=4, market_filter=MarketFilterConfig())
    closes = [100, 101, 103, 106, 110, 115, 121, 110, 95, 80]
    candles = [_candle(i, c) for i, c in enumerate(closes)]
    position = OpenPosition(direction="LONG", quantity=1, entry_price=121)

    signal = strategy.on_bar(_snapshot_for(strategy, candles), position)
    assert signal.action == SignalAction.EXIT


def test_ema_alignment_default_filter_blocks_when_adx_not_yet_available():
    strategy = EMAAlignmentStrategy(fast_period=2, mid_period=3, slow_period=4)  # default market_filter: min_adx=20
    closes = [100, 101, 103, 106, 110, 115, 121]  # only 7 bars -- ADX(14) needs > 28
    candles = [_candle(i, c) for i, c in enumerate(closes)]

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.HOLD


# --- MomentumBreakoutStrategy ----------------------------------------------


def test_momentum_breakout_holds_without_a_prior_session():
    strategy = MomentumBreakoutStrategy(market_filter=MarketFilterConfig())
    candles = [_candle(i, close=100 + i, high=101 + i, low=99 + i, day=1) for i in range(3)]

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.HOLD


def test_momentum_breakout_buys_above_resistance():
    strategy = MomentumBreakoutStrategy(market_filter=MarketFilterConfig(), default_quantity=3)
    day1 = [_candle(i, close=100, high=105, low=95, day=1) for i in range(3)]  # pivot=100, r1=105
    day2_setup = [_candle(i, close=100, high=101, low=99, day=2) for i in range(3)]
    breakout = _candle(3, close=112, high=113, low=111, day=2)  # clears both prev_high(105) and r1(105)
    candles = day1 + day2_setup + [breakout]

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.BUY
    assert signal.quantity == 3
    assert signal.stop_loss == 95  # the support boundary being defended


def test_momentum_breakout_holds_inside_the_range():
    strategy = MomentumBreakoutStrategy(market_filter=MarketFilterConfig())
    day1 = [_candle(i, close=100, high=105, low=95, day=1) for i in range(3)]
    day2 = [_candle(i, close=102, high=103, low=101, day=2) for i in range(3)]  # stays well inside the range
    candles = day1 + day2

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.HOLD


def test_momentum_breakout_exits_on_stop_loss_hit():
    strategy = MomentumBreakoutStrategy(market_filter=MarketFilterConfig())
    position = OpenPosition(direction="LONG", quantity=1, entry_price=112, stop_loss=105, target=119)
    day1 = [_candle(i, close=100, high=105, low=95, day=1) for i in range(3)]
    day2 = [_candle(0, close=112, high=113, low=104, day=2)]  # low dips below the stop-loss of 105
    candles = day1 + day2

    signal = strategy.on_bar(_snapshot_for(strategy, candles), position)
    assert signal.action == SignalAction.EXIT


def test_momentum_breakout_default_filter_requires_relative_volume():
    strategy = MomentumBreakoutStrategy()  # base class default: no filter configured
    from app.strategy.momentum_breakout import FuturesMomentumBreakoutStrategy

    futures_strategy = FuturesMomentumBreakoutStrategy(default_quantity=1)  # default: min_relative_volume=1.3
    day1 = [_candle(i, close=100, high=105, low=95, day=1, volume=1000) for i in range(3)]
    day2_setup = [_candle(i, close=100, high=101, low=99, day=2, volume=1000) for i in range(20)]
    weak_breakout = _candle(20, close=112, high=113, low=111, day=2, volume=1000)  # no volume surge

    candles = day1 + day2_setup + [weak_breakout]
    base_signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    futures_signal = futures_strategy.on_bar(_snapshot_for(futures_strategy, candles), None)

    assert base_signal.action == SignalAction.BUY  # unfiltered base class fires on the breakout alone
    assert futures_signal.action == SignalAction.HOLD  # futures variant demands volume confirmation, which is missing
