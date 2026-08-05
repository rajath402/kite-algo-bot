from datetime import datetime, timedelta


def test_trail_stop_returns_none_when_no_candidate():
    from app.strategy.trailing_stop import trail_stop

    assert trail_stop("LONG", current_stop=95.0, candidate_stop=None) is None


def test_trail_stop_adopts_the_candidate_when_no_stop_exists_yet():
    from app.strategy.trailing_stop import trail_stop

    assert trail_stop("LONG", current_stop=None, candidate_stop=96.0) == 96.0
    assert trail_stop("SHORT", current_stop=None, candidate_stop=104.0) == 104.0


def test_trail_stop_long_only_tightens_upward():
    from app.strategy.trailing_stop import trail_stop

    assert trail_stop("LONG", current_stop=95.0, candidate_stop=97.0) == 97.0  # tightens
    assert trail_stop("LONG", current_stop=95.0, candidate_stop=93.0) is None  # would loosen -- rejected
    assert trail_stop("LONG", current_stop=95.0, candidate_stop=95.0) is None  # unchanged


def test_trail_stop_short_only_tightens_downward():
    from app.strategy.trailing_stop import trail_stop

    assert trail_stop("SHORT", current_stop=105.0, candidate_stop=103.0) == 103.0  # tightens
    assert trail_stop("SHORT", current_stop=105.0, candidate_stop=107.0) is None  # would loosen -- rejected


def test_supertrend_open_position_trails_its_stop_to_the_current_line():
    from app.strategy.base import OpenPosition, SignalAction
    from app.strategy.indicators import SupertrendValue
    from app.strategy.supertrend import SupertrendStrategy
    from tests.test_strategies_extended import _supertrend_snapshot

    strategy = SupertrendStrategy(period=10)
    values = [SupertrendValue(line=95.0, direction="up"), SupertrendValue(line=97.0, direction="up")]
    position = OpenPosition(direction="LONG", quantity=1, entry_price=100.0, stop_loss=95.0)

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), position)

    assert signal.action == SignalAction.HOLD
    assert signal.stop_loss == 97.0


def test_supertrend_open_position_does_not_loosen_its_stop():
    from app.strategy.base import OpenPosition, SignalAction
    from app.strategy.indicators import SupertrendValue
    from app.strategy.supertrend import SupertrendStrategy
    from tests.test_strategies_extended import _supertrend_snapshot

    strategy = SupertrendStrategy(period=10)
    values = [SupertrendValue(line=95.0, direction="up"), SupertrendValue(line=93.0, direction="up")]
    position = OpenPosition(direction="LONG", quantity=1, entry_price=100.0, stop_loss=95.0)

    signal = strategy.on_bar(_supertrend_snapshot(strategy, values), position)

    assert signal.action == SignalAction.HOLD
    assert signal.stop_loss is None  # unchanged -- the engine skips the DB write entirely


def _tick(token, price, minute):
    from app.ingestion.candles import Tick

    return Tick(instrument_token=token, last_price=price, timestamp=datetime(2026, 7, 31, 9, 15) + timedelta(minutes=minute), volume_traded=1000)


class _TrailingStub:
    """A minimal Strategy stub whose on_bar always returns a HOLD carrying a
    fixed stop_loss once a position is open -- deterministic, unlike
    reverse-engineering a real Supertrend flip out of a raw candle series
    (see test_strategies_extended.py's own comment on why that's fragile).
    Exercises exactly the engine-level plumbing this item added: does a
    HOLD-with-stop_loss update the DB without placing any order."""

    name = "trailing_stub"

    def __init__(self, new_stop):
        self.new_stop = new_stop

    @property
    def required_indicators(self):
        return set()

    def on_bar(self, snapshot, position):
        from app.strategy.base import Signal, SignalAction

        if position is None:
            return Signal(SignalAction.BUY, quantity=1, stop_loss=90.0)
        return Signal(SignalAction.HOLD, stop_loss=self.new_stop)


def test_engine_persists_a_trailing_stop_update_without_placing_an_order():
    from app.engine import TradingEngine
    from app.persistence import db as db_module
    from app.persistence.models import OrderIntent, Position
    from sqlmodel import select

    db_module.init_db()
    token = 4242
    engine = TradingEngine(
        instrument_token=token,
        tradingsymbol="TRAILTEST",
        exchange="NSE",
        timeframe=timedelta(minutes=1),
        strategies={"trailing_stub": _TrailingStub(new_stop=95.0)},
        strategies_always_eligible=True,
    )
    engine.on_tick(_tick(token, 100, 0))
    engine.on_tick(_tick(token, 101, 1))  # closes bar 0 -- opens the position (BUY)
    engine.on_tick(_tick(token, 102, 2))  # closes bar 1 -- HOLD with stop_loss=95.0, should update not trade

    with db_module.get_session() as session:
        position = session.exec(select(Position).where(Position.tradingsymbol == "TRAILTEST")).first()
        intent_count = len(session.exec(select(OrderIntent)).all())

    assert position is not None
    assert position.status == "OPEN"
    assert position.stop_loss == 95.0
    # Only one OrderIntent exists (the entry) -- the second bar's
    # HOLD-with-stop_loss was a pure DB update, no intent/order for it.
    assert intent_count == 1
