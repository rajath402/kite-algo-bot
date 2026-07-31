from datetime import datetime, timedelta

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition, SignalAction
from app.strategy.bollinger import BollingerBreakoutStrategy
from app.strategy.indicators import IndicatorEngine, SupertrendValue
from app.strategy.rsi_vwap import RSIVWAPStrategy
from app.strategy.supertrend import SupertrendStrategy

ONE_MIN = timedelta(minutes=1)
TOKEN = 111
SYMBOL = "TESTSTOCK"


def _candle(i, close, high=None, low=None, volume=1000):
    t = datetime(2026, 7, 31, 9, 15) + timedelta(minutes=i)
    high = high if high is not None else close
    low = low if low is not None else close
    return Candle(TOKEN, ONE_MIN, t, t, close, high, low, close, volume)


def _snapshot_for(strategy, candles):
    engine = IndicatorEngine()
    indicators = engine.compute(TOKEN, ONE_MIN, candles, strategy.required_indicators)
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, candles, indicators)


def _run_sequence(strategy, closes, highs=None, lows=None):
    """Feeds closes bar-by-bar, tracking BUY/EXIT transitions like a real
    engine would (position persists across bars until an EXIT signal)."""
    position = None
    saw_buy = saw_sell = saw_exit = False

    for i in range(1, len(closes) + 1):
        candles = [
            _candle(j, closes[j], high=(highs[j] if highs else None), low=(lows[j] if lows else None))
            for j in range(i)
        ]
        snapshot = _snapshot_for(strategy, candles)
        signal = strategy.on_bar(snapshot, position)

        if position is None and signal.action == SignalAction.BUY:
            saw_buy = True
            position = OpenPosition("LONG", signal.quantity, closes[i - 1], signal.stop_loss, signal.target)
        elif position is None and signal.action == SignalAction.SELL:
            saw_sell = True
            position = OpenPosition("SHORT", signal.quantity, closes[i - 1], signal.stop_loss, signal.target)
        elif position is not None and signal.action == SignalAction.EXIT:
            saw_exit = True
            position = None

    return saw_buy, saw_sell, saw_exit


def test_rsi_vwap_buys_on_bullish_momentum_and_exits_on_loss_of_confirmation():
    strategy = RSIVWAPStrategy(rsi_period=5, bullish_threshold=60, bearish_threshold=40, default_quantity=1)
    # a perfectly flat baseline pins RSI at exactly 100 (zero avg_loss) with
    # nothing left to "cross" — a little wiggle keeps RSI meaningfully below
    # 100 so the later rally actually crosses the bullish threshold
    closes = [100, 99, 101, 99, 100, 101, 103, 106, 109, 113, 117, 111, 104, 97, 90, 83]

    saw_buy, _, saw_exit = _run_sequence(strategy, closes)
    assert saw_buy, "expected a BUY once RSI crossed above the bullish threshold with price above VWAP"
    assert saw_exit, "expected an EXIT once momentum/VWAP confirmation was lost"


def test_rsi_vwap_holds_with_insufficient_history():
    strategy = RSIVWAPStrategy(rsi_period=14)
    candles = [_candle(i, 100 + i) for i in range(5)]
    snapshot = _snapshot_for(strategy, candles)
    assert strategy.on_bar(snapshot, None).action == SignalAction.HOLD


def _supertrend_snapshot(strategy, values, close=100.0, high=None, low=None):
    """Supertrend's direction only changes when price actually breaches a
    band edge, which is highly path-dependent — reverse-engineering a price
    series that produces an exact flip sequence is fragile and opaque (see
    the git history of this test file for the two failed attempts). Since
    the indicator math itself is already covered in test_indicators.py,
    it's both more robust and clearer to test the strategy's decision logic
    directly against hand-specified SupertrendValue sequences.
    """
    candles = [_candle(i, close) for i in range(len(values))]
    if high is not None:
        candles[-1].high = high
    if low is not None:
        candles[-1].low = low
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, candles, {strategy._spec: values})


def test_supertrend_buys_on_flip_up():
    strategy = SupertrendStrategy(period=10, multiplier=3.0, default_quantity=3)
    values = [SupertrendValue(line=95.0, direction="down"), SupertrendValue(line=97.0, direction="up")]

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), None)
    assert signal.action == SignalAction.BUY
    assert signal.quantity == 3
    assert signal.stop_loss == 97.0


def test_supertrend_sells_on_flip_down():
    strategy = SupertrendStrategy(period=10, multiplier=3.0)
    values = [SupertrendValue(line=105.0, direction="up"), SupertrendValue(line=103.0, direction="down")]

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), None)
    assert signal.action == SignalAction.SELL
    assert signal.stop_loss == 103.0


def test_supertrend_holds_when_direction_unchanged():
    strategy = SupertrendStrategy(period=10)
    values = [SupertrendValue(line=95.0, direction="up"), SupertrendValue(line=96.0, direction="up")]

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), None)
    assert signal.action == SignalAction.HOLD


def test_supertrend_exits_long_position_on_flip_down():
    strategy = SupertrendStrategy(period=10)
    values = [SupertrendValue(line=95.0, direction="up"), SupertrendValue(line=90.0, direction="down")]
    position = OpenPosition(direction="LONG", quantity=1, entry_price=100.0)

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), position)
    assert signal.action == SignalAction.EXIT
    assert "flipped down" in signal.reason


def test_supertrend_exits_short_position_on_flip_up():
    strategy = SupertrendStrategy(period=10)
    values = [SupertrendValue(line=95.0, direction="down"), SupertrendValue(line=100.0, direction="up")]
    position = OpenPosition(direction="SHORT", quantity=1, entry_price=100.0)

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), position)
    assert signal.action == SignalAction.EXIT
    assert "flipped up" in signal.reason


def test_supertrend_holds_open_position_without_flip():
    strategy = SupertrendStrategy(period=10)
    values = [SupertrendValue(line=95.0, direction="up"), SupertrendValue(line=96.0, direction="up")]
    position = OpenPosition(direction="LONG", quantity=1, entry_price=100.0)

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), position)
    assert signal.action == SignalAction.HOLD


def test_supertrend_exits_via_stop_loss_even_without_a_flip():
    # the shared stop-loss/target safety-net check (from base.Strategy)
    # should still fire even when the trend hasn't flipped yet
    strategy = SupertrendStrategy(period=10)
    values = [SupertrendValue(line=95.0, direction="up"), SupertrendValue(line=96.0, direction="up")]
    position = OpenPosition(direction="LONG", quantity=1, entry_price=100.0, stop_loss=98.0)

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values, low=97.0), position)
    assert signal.action == SignalAction.EXIT
    assert "stop-loss" in signal.reason


def test_supertrend_holds_with_insufficient_history():
    strategy = SupertrendStrategy(period=10)
    signal = strategy.on_bar(_supertrend_snapshot(strategy, [None]), None)
    assert signal.action == SignalAction.HOLD

    signal = strategy.on_bar(_supertrend_snapshot(strategy, [None, None]), None)
    assert signal.action == SignalAction.HOLD


def test_bollinger_breakout_buys_above_upper_band_and_exits_through_middle():
    # With a flat n-1 baseline "a" and one outlier "x" in a period-n window,
    # the upper band works out to exactly (3a + 7x)/10 for period=10 — always
    # strictly below x when x > a, so a single sharp spike reliably breaks out
    # (a period=5 window makes the upper band land exactly ON x — see the
    # derivation in this PR's notes — hence period=10 here, not 5).
    strategy = BollingerBreakoutStrategy(period=10, num_std=2.0, default_quantity=2)
    closes = [100] * 10 + [150, 90, 80, 70]

    saw_buy, _, saw_exit = _run_sequence(strategy, closes)
    assert saw_buy, "expected a BUY once price closed above the upper band"
    assert saw_exit, "expected an EXIT once price reverted back through the middle band"


def test_bollinger_breakout_sells_below_lower_band():
    strategy = BollingerBreakoutStrategy(period=10, num_std=2.0, default_quantity=1)
    closes = [100] * 10 + [50, 110, 120, 130]

    _, saw_sell, saw_exit = _run_sequence(strategy, closes)
    assert saw_sell, "expected a SELL once price closed below the lower band"
    assert saw_exit, "expected an EXIT once price reverted back through the middle band"


def test_bollinger_breakout_holds_with_insufficient_history():
    strategy = BollingerBreakoutStrategy(period=20)
    candles = [_candle(i, 100 + i) for i in range(5)]
    snapshot = _snapshot_for(strategy, candles)
    assert strategy.on_bar(snapshot, None).action == SignalAction.HOLD
