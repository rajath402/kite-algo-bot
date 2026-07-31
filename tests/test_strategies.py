from datetime import datetime, time, timedelta

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition, SignalAction
from app.strategy.ema_crossover import EMACrossoverStrategy
from app.strategy.indicators import IndicatorEngine
from app.strategy.orb import OpeningRangeBreakoutStrategy

ONE_MIN = timedelta(minutes=1)
TOKEN = 111
SYMBOL = "TESTSTOCK"


def _candle(i, close, day=1, high=None, low=None, start_hour=9, start_minute=15):
    t = datetime(2026, 7, day, start_hour, start_minute) + timedelta(minutes=i)
    high = high if high is not None else close
    low = low if low is not None else close
    return Candle(TOKEN, ONE_MIN, t, t, close, high, low, close, 1000)


def _snapshot_for(strategy, candles):
    engine = IndicatorEngine()
    indicators = engine.compute(TOKEN, ONE_MIN, candles, strategy.required_indicators)
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, candles, indicators)


def test_ema_crossover_buys_on_upward_cross_and_exits_on_reversal():
    strategy = EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]

    position = None
    saw_buy = False
    saw_exit = False

    for i in range(1, len(closes) + 1):
        candles = [_candle(j, closes[j]) for j in range(i)]
        snapshot = _snapshot_for(strategy, candles)
        signal = strategy.on_bar(snapshot, position)

        if position is None and signal.action == SignalAction.BUY:
            saw_buy = True
            position = OpenPosition(direction="LONG", quantity=signal.quantity, entry_price=closes[i - 1])
        elif position is not None and signal.action == SignalAction.EXIT:
            saw_exit = True
            position = None

    assert saw_buy, "expected a BUY once the fast EMA crossed above the slow EMA"
    assert saw_exit, "expected an EXIT once the trend reversed"


def test_ema_crossover_holds_with_insufficient_history():
    strategy = EMACrossoverStrategy(fast_period=9, slow_period=21)
    candles = [_candle(i, 100 + i) for i in range(5)]
    snapshot = _snapshot_for(strategy, candles)

    signal = strategy.on_bar(snapshot, None)
    assert signal.action == SignalAction.HOLD


def _orb_opening_candles(high, low, minutes=15):
    """`minutes` candles sitting at the midpoint, except the first which is
    forced to the exact high/low — so the opening range is unambiguously
    (high, low) regardless of how many candles make it up."""
    mid = (high + low) / 2
    candles = [_candle(i, mid, high=mid, low=mid) for i in range(minutes)]
    candles[0].high = high
    candles[0].low = low
    return candles


def test_orb_holds_while_range_still_forming():
    strategy = OpeningRangeBreakoutStrategy(opening_range_minutes=15, market_open=time(9, 15))
    candles = _orb_opening_candles(high=105, low=95)[:10]  # only 10 of 15 minutes elapsed
    snapshot = _snapshot_for(strategy, candles)

    signal = strategy.on_bar(snapshot, None)
    assert signal.action == SignalAction.HOLD


def test_orb_buys_on_upside_breakout_with_sl_and_target():
    strategy = OpeningRangeBreakoutStrategy(opening_range_minutes=15, market_open=time(9, 15), default_quantity=5)
    opening = _orb_opening_candles(high=105, low=95)
    breakout = _candle(15, close=107, high=107, low=106)
    candles = opening + [breakout]

    snapshot = _snapshot_for(strategy, candles)
    signal = strategy.on_bar(snapshot, None)

    assert signal.action == SignalAction.BUY
    assert signal.quantity == 5
    assert signal.stop_loss == 95
    assert signal.target == 107 + (105 - 95)


def test_orb_sells_on_downside_breakout():
    strategy = OpeningRangeBreakoutStrategy(opening_range_minutes=15, market_open=time(9, 15))
    opening = _orb_opening_candles(high=105, low=95)
    breakout = _candle(15, close=93, high=94, low=92)
    candles = opening + [breakout]

    snapshot = _snapshot_for(strategy, candles)
    signal = strategy.on_bar(snapshot, None)

    assert signal.action == SignalAction.SELL
    assert signal.stop_loss == 105
    assert signal.target == 93 - (105 - 95)


def test_orb_exits_open_position_when_stop_loss_hit():
    strategy = OpeningRangeBreakoutStrategy(opening_range_minutes=15, market_open=time(9, 15))
    opening = _orb_opening_candles(high=105, low=95)
    after_entry = _candle(15, close=107, high=107, low=98)  # dips down to 98, above SL of 95
    stopped_out = _candle(16, close=94, high=98, low=94)  # low touches below SL 95

    position = OpenPosition(direction="LONG", quantity=5, entry_price=107, stop_loss=95, target=117)

    candles = opening + [after_entry]
    snapshot = _snapshot_for(strategy, candles)
    assert strategy.on_bar(snapshot, position).action == SignalAction.HOLD

    candles = opening + [after_entry, stopped_out]
    snapshot = _snapshot_for(strategy, candles)
    signal = strategy.on_bar(snapshot, position)
    assert signal.action == SignalAction.EXIT
