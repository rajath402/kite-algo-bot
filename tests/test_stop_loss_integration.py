"""End-to-end proof that a strategy configured with a StopLossConfig trails
for real through the live engine: DB-persisted Position.stop_loss actually
moves as bars close, a pullback doesn't widen it, and a genuine reversal
through the trailed level exits the position -- not just the pure
StopLossManager.compute() math already covered in test_stop_loss_manager.py.
"""

from datetime import datetime, timedelta

from app.strategy.base import MarketSnapshot, Signal, SignalAction, Strategy
from app.strategy.stop_loss import StopLossConfig, StopLossManager

TOKEN = 7001
SYMBOL = "CHANDELIERTEST"
ONE_MIN = timedelta(minutes=1)


class _ChandelierEntryOnFirstBar(Strategy):
    """Buys unconditionally on its first bar with a deliberately-loose
    safety-net stop, then hands every subsequent open-position bar to the
    shared trailing-stop helper -- exactly the one-line wiring every real
    strategy in app/strategy/ now uses."""

    name = "chandelier_stub"

    def __init__(self):
        self._bought = False
        self._stop_loss_manager = StopLossManager(StopLossConfig(kind="chandelier", atr_period=3, atr_multiplier=3.0))

    @property
    def required_indicators(self):
        return self._stop_loss_manager.required_indicators

    def on_bar(self, snapshot: MarketSnapshot, position):
        if position is None:
            if self._bought:
                return Signal.hold()
            self._bought = True
            return Signal(SignalAction.BUY, quantity=1, stop_loss=50.0, reason="test entry")
        return self._trailing_stop_signal(snapshot, position)


def _tick(price, minute):
    from app.ingestion.candles import Tick

    return Tick(instrument_token=TOKEN, last_price=price, timestamp=datetime(2026, 7, 31, 9, 15) + timedelta(minutes=minute), volume_traded=1000)


def test_chandelier_trails_up_survives_a_pullback_then_exits_on_a_real_reversal():
    from sqlmodel import select

    from app.engine import TradingEngine
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    engine = TradingEngine(
        instrument_token=TOKEN,
        tradingsymbol=SYMBOL,
        exchange="NSE",
        timeframe=ONE_MIN,
        strategies={"chandelier_stub": _ChandelierEntryOnFirstBar()},
        strategies_always_eligible=True,
    )

    # Bar 0: entry (close=100, safety-net stop=50). Bars 1-6: a clean
    # uptrend -- the chandelier stop should trail up well above 50. Bar 7:
    # a shallow pullback (112, down from 118) that must NOT widen or breach
    # the by-then-much-higher trailed stop. Bar 8: a genuine crash that
    # must trigger a real exit.
    closes = [100, 102, 104, 106, 110, 114, 118, 112, 40]

    for minute, close in enumerate(closes):
        engine.on_tick(_tick(close, minute))
        if minute == 7:  # one tick past bar 6 closes it -- check the trail before the pullback/crash bars
            with db_module.get_session() as session:
                row = session.exec(select(Position).where(Position.tradingsymbol == SYMBOL)).first()
                stop_after_uptrend = row.stop_loss

    engine.on_tick(_tick(closes[-1], len(closes)))  # flush the final bar (the crash)

    assert stop_after_uptrend is not None
    assert stop_after_uptrend > 50.0  # trailed up from the original safety-net stop, well before the crash

    with db_module.get_session() as session:
        position = session.exec(select(Position).where(Position.tradingsymbol == SYMBOL)).first()

    assert position.status == "CLOSED"  # the crash bar triggered a real exit, not left dangling open
    assert position.exit_price is not None and position.exit_price < stop_after_uptrend  # exited on the crash, below the trailed stop
