from datetime import datetime, timedelta

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, SignalAction
from app.strategy.indicators import Series, SupertrendValue
from app.strategy.supertrend import EquityTrendFollowingStrategy

ONE_MIN = timedelta(minutes=1)
TOKEN = 222
SYMBOL = "TESTEQ"


def _candle(i, close):
    t = datetime(2026, 7, 1, 9, 15) + timedelta(minutes=i)
    return Candle(TOKEN, ONE_MIN, t, t, close, close, close, close, 1000)


def _snapshot(strategy, values, ema_value=None, adx_value=None, close=None):
    close = close if close is not None else values[-1].line + 1
    candles = [_candle(i, close) for i in range(len(values))]
    indicators = {strategy._spec: values}
    if strategy._trend_ema_spec is not None:
        indicators[strategy._trend_ema_spec] = Series([ema_value if ema_value is not None else float("nan")])
    indicators[strategy._adx_spec] = Series([adx_value if adx_value is not None else float("nan")])
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, candles, indicators)


# --- EquityTrendFollowingStrategy -----------------------------------------


def test_equity_trend_following_blocks_flip_without_ema_and_adx_confirmation():
    strategy = EquityTrendFollowingStrategy(period=10, multiplier=3.0)
    values = [SupertrendValue(line=95.0, direction="down"), SupertrendValue(line=97.0, direction="up")]

    signal = strategy.on_bar(_snapshot(strategy, values), None)
    assert signal.action == SignalAction.HOLD


def test_equity_trend_following_fires_flip_when_ema_and_adx_confirm():
    strategy = EquityTrendFollowingStrategy(period=10, multiplier=3.0, default_quantity=3)
    values = [SupertrendValue(line=95.0, direction="down"), SupertrendValue(line=97.0, direction="up")]

    signal = strategy.on_bar(_snapshot(strategy, values, ema_value=90.0, adx_value=25.0, close=100.0), None)
    assert signal.action == SignalAction.BUY
    assert signal.quantity == 3


def test_equity_trend_following_blocks_when_price_is_on_the_wrong_side_of_trend_ema():
    strategy = EquityTrendFollowingStrategy(period=10, multiplier=3.0)
    values = [SupertrendValue(line=95.0, direction="down"), SupertrendValue(line=97.0, direction="up")]

    signal = strategy.on_bar(_snapshot(strategy, values, ema_value=110.0, adx_value=25.0, close=100.0), None)
    assert signal.action == SignalAction.HOLD


def test_equity_trend_following_does_not_mutate_plain_supertrend_defaults():
    # equity_trend_following must not have changed plain SupertrendStrategy's
    # own (permissive, no EMA/ADX) defaults -- they're two distinct names.
    from app.strategy.supertrend import SupertrendStrategy

    plain = SupertrendStrategy()
    assert plain.trend_ema_period is None
    assert plain.market_filter.min_adx is None


# --- Registry wiring: momentum_breakout is an equity strategy now ---


def test_equity_registry_includes_the_new_expansion_strategies():
    from app.strategy.registry import AVAILABLE_STRATEGIES

    assert "momentum_breakout" in AVAILABLE_STRATEGIES
    assert "equity_trend_following" in AVAILABLE_STRATEGIES


def test_equity_registry_excludes_the_negative_edge_strategies():
    """rsi_vwap, bollinger_breakout, and vwap_pullback were removed from
    equity auto-trading after real trade data showed all three losing money
    even before transaction costs -- see app/strategy/registry.py."""
    from app.strategy.registry import AVAILABLE_STRATEGIES

    assert "rsi_vwap" not in AVAILABLE_STRATEGIES
    assert "bollinger_breakout" not in AVAILABLE_STRATEGIES
    assert "vwap_pullback" not in AVAILABLE_STRATEGIES


def test_equity_registry_does_not_leak_futures_or_options_names():
    from app.strategy.registry import AVAILABLE_STRATEGIES

    assert "futures_vwap_pullback" not in AVAILABLE_STRATEGIES
    assert "options_vwap_pullback" not in AVAILABLE_STRATEGIES
    assert "futures_momentum_breakout" not in AVAILABLE_STRATEGIES
