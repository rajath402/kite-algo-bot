from datetime import datetime, timedelta
from unittest.mock import patch

TOKEN = 111
SYMBOL = "TESTSTOCK"
ONE_MIN = timedelta(minutes=1)


def _tick(price, minute, volume):
    from app.ingestion.candles import Tick

    return Tick(
        instrument_token=TOKEN,
        last_price=price,
        timestamp=datetime(2026, 7, 31, 9, 15) + timedelta(minutes=minute),
        volume_traded=volume,
    )


def _make_engine(strategies=None, lot_size=1, strategies_always_eligible=False):
    from app.engine import TradingEngine
    from app.strategy.ema_crossover import EMACrossoverStrategy

    if strategies is None:
        strategies = {"ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)}
    return TradingEngine(
        instrument_token=TOKEN,
        tradingsymbol=SYMBOL,
        exchange="NSE",
        timeframe=ONE_MIN,
        strategies=strategies,
        lot_size=lot_size,
        strategies_always_eligible=strategies_always_eligible,
    )


def test_engine_opens_and_closes_a_paper_position_on_crossover():
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()  # active_strategy defaults to "ema_crossover", trading_mode defaults to PAPER

    engine = _make_engine()
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
    engine.on_tick(_tick(90, minute=len(closes), volume=1000))  # flush the final bar

    with db_module.get_session() as session:
        from sqlmodel import select

        positions = session.exec(select(Position)).all()

    assert len(positions) >= 1
    closed = [p for p in positions if p.status == "CLOSED"]
    assert len(closed) >= 1
    assert closed[0].strategy_name == "ema_crossover"
    assert closed[0].quantity == 2
    assert closed[0].net_pnl is not None


def test_a_strategy_not_named_active_strategy_cannot_open_new_positions_by_default():
    """Legacy single-instrument mode's gate: only config.active_strategy (or
    auto_select_enabled) may open a brand-new entry. Named 'not_the_active_one'
    so it can never accidentally match config.active_strategy's default."""
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from app.strategy.ema_crossover import EMACrossoverStrategy

    db_module.init_db()  # active_strategy defaults to "ema_crossover", auto_select_enabled defaults to False

    engine = _make_engine(
        strategies={"not_the_active_one": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)}
    )
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
    engine.on_tick(_tick(90, minute=len(closes), volume=1000))

    with db_module.get_session() as session:
        from sqlmodel import select

        positions = session.exec(select(Position)).all()

    assert positions == []


def test_strategies_always_eligible_lets_a_non_active_strategy_open_new_positions():
    """The Futures/Options-module fix: strategies_always_eligible=True must
    let a strategy open a new entry even though it's neither
    config.active_strategy nor auto_select_enabled — both equity-only gates
    that mean nothing to an engine the Futures/Options modules built."""
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from app.strategy.ema_crossover import EMACrossoverStrategy

    db_module.init_db()

    engine = _make_engine(
        strategies={"not_the_active_one": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)},
        strategies_always_eligible=True,
    )
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
    engine.on_tick(_tick(90, minute=len(closes), volume=1000))

    with db_module.get_session() as session:
        from sqlmodel import select

        positions = session.exec(select(Position)).all()

    assert len(positions) >= 1
    assert positions[0].strategy_name == "not_the_active_one"


def test_only_the_highest_priority_strategy_opens_when_multiple_agree_on_the_same_bar():
    """Two strategies that fire an identical BUY on the same bar (auto-select
    -style eligibility) must result in exactly ONE position on that bar,
    owned by whichever comes first in the strategies dict -- not one each.
    Stops right at the collision bar (rather than running the full
    sequence) so a later, separate signal on a different bar (e.g. the
    other strategy legitimately entering once the first one's position
    closes) can't be mistaken for the same collision."""
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from sqlmodel import select

    db_module.init_db()
    engine = _make_engine(
        strategies={
            "strat_a": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2),
            "strat_b": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2),
        },
        strategies_always_eligible=True,
    )
    # Rising into the first EMA9/EMA21 cross (both strategies fire the same
    # BUY on this bar) -- deliberately stopping here, one bar past the cross,
    # rather than continuing into the later reversal used by other tests.
    closes = [100, 100, 100, 100, 100, 101, 103, 106]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
    engine.on_tick(_tick(106, minute=len(closes), volume=1000))  # flush the crossover bar

    with db_module.get_session() as session:
        positions = session.exec(select(Position)).all()

    assert len(positions) == 1  # not two, even though both strategies fired the same BUY on the same bar
    assert positions[0].strategy_name == "strat_a"  # first in the strategies dict wins


def test_the_losing_strategy_can_still_open_once_the_winners_position_closes():
    """Losing a bar to a higher-priority strategy isn't a permanent
    disqualification -- once that strategy's position closes, the slot is
    open again and the other strategy can take it."""
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from app.strategy.base import MarketSnapshot, Signal, SignalAction, Strategy
    from sqlmodel import select

    class _BuyThenExitAfterOneBar(Strategy):
        def __init__(self, name):
            self.name = name
            self._holding = False

        @property
        def required_indicators(self):
            return set()

        def on_bar(self, snapshot: MarketSnapshot, position):
            if position is None:
                return Signal(SignalAction.BUY, quantity=1)
            if self._holding:
                return Signal(SignalAction.EXIT)
            self._holding = True
            return Signal.hold()

    class _AlwaysBuyIfFlat(Strategy):
        def __init__(self, name):
            self.name = name

        @property
        def required_indicators(self):
            return set()

        def on_bar(self, snapshot: MarketSnapshot, position):
            return Signal(SignalAction.BUY, quantity=1) if position is None else Signal.hold()

    db_module.init_db()
    engine = _make_engine(
        strategies={"strat_a_wins_first": _BuyThenExitAfterOneBar("strat_a_wins_first"), "strat_b_always_wants_in": _AlwaysBuyIfFlat("strat_b_always_wants_in")},
        strategies_always_eligible=True,
    )
    for i in range(4):
        engine.on_tick(_tick(100, minute=i, volume=1000))
    engine.on_tick(_tick(100, minute=4, volume=1000))  # flush

    with db_module.get_session() as session:
        positions = session.exec(select(Position)).all()

    by_strategy = {p.strategy_name: p for p in positions}
    assert set(by_strategy) == {"strat_a_wins_first", "strat_b_always_wants_in"}
    assert by_strategy["strat_a_wins_first"].status == "CLOSED"
    # No bar ever has two OPEN positions on the same symbol at once, even
    # across this hand-off.
    assert len(positions) == 2


def test_engine_updates_last_price_on_open_positions():
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    engine = _make_engine()

    # rising prices trigger a BUY but not yet the reversal that would EXIT
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
    engine.on_tick(_tick(115, minute=len(closes), volume=1000))  # flush

    with db_module.get_session() as session:
        from sqlmodel import select

        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()

    assert len(open_positions) == 1
    assert open_positions[0].last_price is not None


def test_engine_alerts_on_trade_entry_and_exit():
    from app.persistence import db as db_module

    db_module.init_db()
    engine = _make_engine()
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]

    with (
        patch("app.engine.alert_trade_entry") as mock_entry,
        patch("app.engine.alert_trade_exit") as mock_exit,
    ):
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
        engine.on_tick(_tick(90, minute=len(closes), volume=1000))  # flush

    mock_entry.assert_called_once()
    assert mock_entry.call_args[0][:3] == ("ema_crossover", SYMBOL, "BUY")
    mock_exit.assert_called_once()
    assert mock_exit.call_args[0][0] == "ema_crossover"
    assert mock_exit.call_args[0][1] == SYMBOL


def test_engine_rounds_entry_quantity_to_lot_size():
    """signal.quantity means LOTS, not raw units (see app/execution/risk_manager.py) —
    a strategy requesting more lots than capital affords gets rounded down
    to however many WHOLE lots do fit, not rejected outright."""
    from app.persistence import db as db_module
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from sqlmodel import select
    from app.persistence.models import Position

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.max_capital_per_trade = 20_000  # affords 2 whole lots of 75 at ~115/unit, not all 3 requested
        session.add(config)
        session.commit()

    strategy = EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=3)  # "3 lots"
    engine = _make_engine(strategies={"ema_crossover": strategy}, lot_size=75)

    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
    engine.on_tick(_tick(115, minute=len(closes), volume=1000))  # flush

    with db_module.get_session() as session:
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()

    assert len(open_positions) == 1
    assert open_positions[0].quantity == 150  # 2 whole lots of 75, not the 3 (225) requested
