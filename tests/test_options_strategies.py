from datetime import datetime, timedelta

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition, SignalAction
from app.strategy.indicators import IndicatorEngine
from app.strategy.market_filter import MarketFilterConfig
from app.strategy.orb import OptionsOpeningRangeBreakoutStrategy
from app.strategy.registry import AVAILABLE_OPTIONS_STRATEGIES, build_default_options_strategies
from app.strategy.supertrend import OptionsTrendFollowingStrategy
from app.strategy.volatility_expansion import VolatilityExpansionStrategy
from app.strategy.vwap_pullback import OptionsVWAPPullbackStrategy

ONE_MIN = timedelta(minutes=1)
TOKEN = 111
SYMBOL = "TESTIDX"


def _candle(i, close, high=None, low=None, volume=1000):
    t = datetime(2026, 7, 31, 9, 15) + timedelta(minutes=i)
    high = high if high is not None else close
    low = low if low is not None else close
    return Candle(TOKEN, ONE_MIN, t, t, close, high, low, close, volume)


def _snapshot_for(strategy, candles):
    engine = IndicatorEngine()
    indicators = engine.compute(TOKEN, ONE_MIN, candles, strategy.required_indicators)
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, candles, indicators)


def _tight_range_candles(n=20):
    return [_candle(i, 100, high=100.5, low=99.5) for i in range(n)]


# --- Registry: the four Options strategies exist and are distinct from equity/futures ---


def test_options_registry_has_the_four_named_strategies():
    assert set(AVAILABLE_OPTIONS_STRATEGIES.keys()) == {
        "options_orb",
        "options_vwap_pullback",
        "options_volatility_expansion",
        "options_trend_following",
    }


def test_build_default_options_strategies_instantiates_each():
    strategies = build_default_options_strategies()
    assert set(strategies.keys()) == set(AVAILABLE_OPTIONS_STRATEGIES.keys())


# --- VolatilityExpansionStrategy -----------------------------------------


def test_volatility_expansion_holds_without_atr_expansion():
    strategy = VolatilityExpansionStrategy(market_filter=MarketFilterConfig())
    candles = _tight_range_candles(21)  # no breakout bar at all -- stays inside the bands, ATR never expands

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.HOLD


def test_volatility_expansion_buys_on_upward_breakout_with_atr_expansion():
    strategy = VolatilityExpansionStrategy(market_filter=MarketFilterConfig())
    candles = _tight_range_candles(20)
    candles.append(_candle(20, close=112, high=113, low=99))  # wide bar breaks above the upper band

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.BUY


def test_volatility_expansion_sells_on_downward_breakout_with_atr_expansion():
    strategy = VolatilityExpansionStrategy(market_filter=MarketFilterConfig())
    candles = _tight_range_candles(20)
    candles.append(_candle(20, close=88, high=100.5, low=87))  # wide bar breaks below the lower band

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.SELL


def test_volatility_expansion_exits_long_on_reversion_through_middle_band():
    strategy = VolatilityExpansionStrategy(market_filter=MarketFilterConfig())
    candles = _tight_range_candles(20)
    middle_now = _snapshot_for(strategy, candles).indicators[strategy._bollinger_spec][1].latest

    position = OpenPosition(direction="LONG", quantity=1, entry_price=105)
    candles.append(_candle(20, close=middle_now - 1, high=100.5, low=middle_now - 2))

    signal = strategy.on_bar(_snapshot_for(strategy, candles), position)
    assert signal.action == SignalAction.EXIT


def test_volatility_expansion_default_filter_requires_relative_volume():
    strategy = VolatilityExpansionStrategy()  # default: min_relative_volume=1.3
    candles = _tight_range_candles(20)
    candles.append(_candle(20, close=112, high=113, low=99, volume=1000))  # no volume surge vs the flat baseline

    signal = strategy.on_bar(_snapshot_for(strategy, candles), None)
    assert signal.action == SignalAction.HOLD


# --- Options reuse subclasses just carry the right name/defaults --------


def test_options_orb_is_an_opening_range_breakout_subclass_with_its_own_name():
    strategy = OptionsOpeningRangeBreakoutStrategy()
    assert strategy.name == "options_orb"
    assert strategy.market_filter.min_adx == 20


def test_options_vwap_pullback_is_a_vwap_pullback_subclass_with_its_own_name():
    strategy = OptionsVWAPPullbackStrategy()
    assert strategy.name == "options_vwap_pullback"
    assert strategy.market_filter.min_relative_volume == 1.2


def test_options_trend_following_is_a_supertrend_subclass_with_its_own_name():
    strategy = OptionsTrendFollowingStrategy()
    assert strategy.name == "options_trend_following"
    assert strategy.trend_ema_period == 20
    assert strategy.market_filter.min_adx == 20
