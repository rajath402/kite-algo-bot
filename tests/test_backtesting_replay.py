import math
from datetime import datetime, timedelta

from app.config import InstrumentMode
from app.execution.risk_manager import RiskLimits
from app.strategy.base import Signal, SignalAction, Strategy

TOKEN = 1
SYMBOL = "TESTX"
ONE_MIN = timedelta(minutes=1)

DEFAULT_LIMITS = RiskLimits(
    max_capital_allocated=100_000,
    max_capital_per_trade=10_000,
    max_concurrent_positions=2,
    circuit_breaker_tripped=False,
)


def _candles(closes):
    from app.ingestion.candles import Candle

    base = datetime(2025, 1, 1, 9, 15)
    return [
        Candle(
            instrument_token=TOKEN,
            timeframe=ONE_MIN,
            start_time=base + timedelta(minutes=i),
            end_time=base + timedelta(minutes=i + 1),
            open=price,
            high=price,
            low=price,
            close=price,
            volume=1000,
        )
        for i, price in enumerate(closes)
    ]


def _scripted_strategy(signals):
    class ScriptedStrategy(Strategy):
        name = "scripted"

        def __init__(self):
            self._signals = list(signals)

        @property
        def required_indicators(self):
            return set()

        def on_bar(self, snapshot, position):
            return self._signals.pop(0)

    return ScriptedStrategy()


def test_run_single_strategy_pins_exact_pnl_for_buy_then_exit():
    from backtesting.replay import run_single_strategy
    from paper_trading.cost_model import CostModel

    closes = [100, 100, 100, 105, 105, 110]
    signals = [
        Signal.hold(),
        Signal.hold(),
        Signal(SignalAction.BUY, quantity=10),
        Signal.hold(),
        Signal.hold(),
        Signal(SignalAction.EXIT),
    ]
    strategy = _scripted_strategy(signals)

    result = run_single_strategy(
        strategy,
        _candles(closes),
        TOKEN,
        SYMBOL,
        ONE_MIN,
        risk_limits=DEFAULT_LIMITS,
        use_risk_gate=False,
    )

    assert result.trade_count == 1
    trade = result.trades[0]
    assert trade.entry_price == 100
    assert trade.exit_price == 110
    assert trade.quantity == 10

    expected_charges = CostModel().compute(100 * 10, 110 * 10, instrument_mode=InstrumentMode.EQUITY_INTRADAY)
    expected_gross = (110 - 100) * 10
    assert trade.gross_pnl == expected_gross
    assert trade.costs == expected_charges.total
    assert trade.net_pnl == expected_gross - expected_charges.total


def test_exit_fills_at_bar_close_not_stop_loss_price():
    from backtesting.replay import run_single_strategy

    closes = [100, 100, 95]  # bar 3's low would breach a stop-loss of 97, but strategy explicitly EXITs
    signals = [
        Signal(SignalAction.BUY, quantity=5, stop_loss=97.0),
        Signal.hold(),
        Signal(SignalAction.EXIT),
    ]
    strategy = _scripted_strategy(signals)

    result = run_single_strategy(
        strategy, _candles(closes), TOKEN, SYMBOL, ONE_MIN, risk_limits=DEFAULT_LIMITS, use_risk_gate=False
    )

    assert result.trades[0].exit_price == 95  # the bar's own close, not the 97 stop-loss level


def test_use_risk_gate_caps_quantity_vs_raw_signal_quantity():
    from backtesting.replay import run_single_strategy

    closes = [100, 100]
    tight_limits = RiskLimits(
        max_capital_allocated=100_000, max_capital_per_trade=500, max_concurrent_positions=2, circuit_breaker_tripped=False
    )

    gated = run_single_strategy(
        _scripted_strategy([Signal(SignalAction.BUY, quantity=100), Signal.hold()]),
        _candles(closes),
        TOKEN,
        SYMBOL,
        ONE_MIN,
        risk_limits=tight_limits,
        use_risk_gate=True,
    )
    ungated = run_single_strategy(
        _scripted_strategy([Signal(SignalAction.BUY, quantity=100), Signal.hold()]),
        _candles(closes),
        TOKEN,
        SYMBOL,
        ONE_MIN,
        risk_limits=tight_limits,
        use_risk_gate=False,
    )

    assert gated.trades[0].quantity == 5  # capped: 500 // 100
    assert ungated.trades[0].quantity == 100  # raw signal quantity, sizing bypassed


def test_null_rate_limiter_always_allows():
    from backtesting.replay import NullRateLimiter

    limiter = NullRateLimiter()
    assert all(limiter.allow() for _ in range(1000))


def test_all_hold_produces_no_trades_and_flat_equity_curve():
    from backtesting.replay import run_single_strategy

    closes = [100, 101, 99, 102]
    strategy = _scripted_strategy([Signal.hold() for _ in closes])

    result = run_single_strategy(
        strategy, _candles(closes), TOKEN, SYMBOL, ONE_MIN, risk_limits=DEFAULT_LIMITS, use_risk_gate=False
    )

    assert result.trades == []
    assert len(result.equity_curve) == len(closes)
    assert all(pnl == 0.0 for _, pnl in result.equity_curve)


def test_tick_size_none_leaves_fills_at_the_raw_candle_close():
    from backtesting.replay import run_single_strategy

    closes = [100.02, 100.02, 100.08]
    signals = [Signal(SignalAction.BUY, quantity=10), Signal.hold(), Signal(SignalAction.EXIT)]

    result = run_single_strategy(
        _scripted_strategy(signals), _candles(closes), TOKEN, SYMBOL, ONE_MIN, risk_limits=DEFAULT_LIMITS, use_risk_gate=False
    )

    assert result.trades[0].entry_price == 100.02
    assert result.trades[0].exit_price == 100.08


def test_tick_size_rounds_fills_to_the_nearest_tick():
    from backtesting.replay import run_single_strategy

    closes = [100.02, 100.02, 100.08]
    signals = [Signal(SignalAction.BUY, quantity=10), Signal.hold(), Signal(SignalAction.EXIT)]

    result = run_single_strategy(
        _scripted_strategy(signals),
        _candles(closes),
        TOKEN,
        SYMBOL,
        ONE_MIN,
        risk_limits=DEFAULT_LIMITS,
        use_risk_gate=False,
        tick_size=0.05,
    )

    assert math.isclose(result.trades[0].entry_price, 100.00)  # 100.02 -> nearest 0.05 multiple
    assert math.isclose(result.trades[0].exit_price, 100.10)  # 100.08 -> nearest 0.05 multiple


def test_tick_size_also_applies_to_the_end_of_data_force_close():
    from backtesting.replay import run_single_strategy

    closes = [100, 100, 100.08]
    signals = [Signal.hold(), Signal.hold(), Signal(SignalAction.BUY, quantity=10)]

    result = run_single_strategy(
        _scripted_strategy(signals), _candles(closes), TOKEN, SYMBOL, ONE_MIN, risk_limits=DEFAULT_LIMITS, use_risk_gate=False, tick_size=0.05
    )

    assert math.isclose(result.trades[0].exit_price, 100.10)


def test_open_position_at_end_of_data_is_force_closed():
    from backtesting.replay import run_single_strategy

    closes = [100, 100, 105]
    signals = [Signal.hold(), Signal.hold(), Signal(SignalAction.BUY, quantity=10)]
    strategy = _scripted_strategy(signals)

    result = run_single_strategy(
        strategy, _candles(closes), TOKEN, SYMBOL, ONE_MIN, risk_limits=DEFAULT_LIMITS, use_risk_gate=False
    )

    assert result.trade_count == 1
    assert result.trades[0].status == "CLOSED"
    assert result.trades[0].exit_price == 105  # closed at the final candle's own close


def test_hold_with_stop_loss_updates_the_open_position_without_a_trade():
    """Backtesting parity fix: a HOLD signal carrying a stop_loss (see
    app/strategy/stop_loss.py) must update the open position's stop in
    place, exactly like app/engine.py::apply_trailing_stop_update does
    live/paper -- not be silently dropped as a no-op HOLD."""
    from backtesting.replay import run_single_strategy

    closes = [100, 100, 100, 100]
    signals = [
        Signal(SignalAction.BUY, quantity=10, stop_loss=90.0),
        Signal(SignalAction.HOLD, stop_loss=95.0),  # trailing update -- no trade recorded
        Signal(SignalAction.HOLD),  # bare hold -- must not clobber the trailed stop back to None
        Signal(SignalAction.EXIT),
    ]
    strategy = _scripted_strategy(signals)

    result = run_single_strategy(
        strategy, _candles(closes), TOKEN, SYMBOL, ONE_MIN, risk_limits=DEFAULT_LIMITS, use_risk_gate=False
    )

    assert result.trade_count == 1  # only the BUY -> EXIT pair, the HOLDs created no trades
    assert result.trades[0].stop_loss == 95.0  # reflects the trailed update, not the original 90.0
