from datetime import datetime, timedelta
from unittest.mock import patch

from app.config import InstrumentMode, TradingMode


def _open_position(session, tradingsymbol, entry_price, quantity, last_price, loss_since=None, mode=TradingMode.PAPER):
    from app.persistence.models import OrderIntent, Position

    intent = OrderIntent(
        id=f"intent-{tradingsymbol}-{quantity}-{entry_price}",
        strategy_name="ema_crossover",
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol=tradingsymbol,
        exchange="NSE",
        transaction_type="BUY",
        quantity=quantity,
        order_type="MARKET",
        product="MIS",
        mode=mode,
        status="CONFIRMED",
    )
    session.add(intent)
    session.commit()
    session.refresh(intent)

    position = Position(
        opening_intent_id=intent.id,
        strategy_name="ema_crossover",
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol=tradingsymbol,
        exchange="NSE",
        direction="LONG",
        quantity=quantity,
        mode=mode,
        entry_price=entry_price,
        entry_time=datetime(2026, 7, 31, 9, 15),
        last_price=last_price,
        loss_since=loss_since,
        status="OPEN",
    )
    session.add(position)
    session.commit()
    return position


def test_going_underwater_starts_the_clock_without_closing_immediately():
    from app.execution import stale_loss_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, "RELIANCE", entry_price=100, quantity=10, last_price=95)  # -50 unrealized

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        stale_loss_exit.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 20))

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "OPEN"
    assert position.loss_since == datetime(2026, 7, 31, 9, 20)


def test_closes_after_continuously_underwater_past_the_threshold():
    from app.execution import stale_loss_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.stale_loss_minutes = 5
        session.add(config)
        session.commit()
        _open_position(
            session, "RELIANCE", entry_price=100, quantity=10, last_price=95,
            loss_since=datetime(2026, 7, 31, 9, 15),  # already 6 minutes underwater as of 9:21
        )

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with patch("app.execution.stale_loss_exit.alert_trade_exit"):
            stale_loss_exit.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 21))

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import EventLog, Position

        position = session.exec(select(Position)).first()
        events = session.exec(select(EventLog).where(EventLog.event_type == "STALE_LOSS_EXIT")).all()

    assert position.status == "CLOSED"
    assert len(events) == 1


def test_does_not_close_before_the_threshold_elapses():
    from app.execution import stale_loss_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.stale_loss_minutes = 5
        session.add(config)
        session.commit()
        _open_position(
            session, "RELIANCE", entry_price=100, quantity=10, last_price=95,
            loss_since=datetime(2026, 7, 31, 9, 18),  # only 3 minutes underwater as of 9:21
        )

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        stale_loss_exit.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 21))

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "OPEN"


def test_recovering_to_a_profit_resets_the_clock():
    """The rule is CONTINUOUS underwater time, not cumulative — a brief dip
    into profit must reset loss_since, so a subsequent dip starts a fresh
    5-minute window rather than immediately closing."""
    from app.execution import stale_loss_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(
            session, "RELIANCE", entry_price=100, quantity=10, last_price=110,  # +100, currently profitable
            loss_since=datetime(2026, 7, 31, 9, 10),  # was underwater a while ago
        )

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        stale_loss_exit.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 25))

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "OPEN"
    assert position.loss_since is None


def test_disabled_flag_never_force_closes_regardless_of_duration():
    from app.execution import stale_loss_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.stale_loss_exit_enabled = False
        session.add(config)
        session.commit()
        _open_position(
            session, "RELIANCE", entry_price=100, quantity=10, last_price=95,
            loss_since=datetime(2026, 7, 31, 8, 0),  # hours underwater
        )

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        stale_loss_exit.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 25))

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "OPEN"


def test_stale_position_with_no_tick_yet_is_skipped_without_crashing():
    from app.execution import stale_loss_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, "RELIANCE", entry_price=100, quantity=10, last_price=None)

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        stale_loss_exit.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 25))  # must not raise

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "OPEN"


def test_engine_force_exits_a_position_stuck_in_loss_past_the_threshold():
    """Integration check: TradingEngine.on_bar_close() actually wires up the
    stale-loss check, independent of any strategy's own exit signal. The
    position is seeded directly (like app/execution/circuit_breaker.py's own
    engine-integration tests do) rather than opened organically, and every
    tick after that is a constant price — EMA9/EMA21 both settle on that
    same value from the very first bar and never cross, so on_bar() holds
    every bar and only the stale-loss timer can close it."""
    from app.persistence import db as db_module
    from tests.test_engine import SYMBOL, _make_engine, _tick

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.stale_loss_minutes = 5
        session.add(config)
        session.commit()
        _open_position(session, SYMBOL, entry_price=100, quantity=2, last_price=None)

    engine = _make_engine()
    # 7 one-minute bars at a constant, lower price: last_price goes
    # underwater on the first bar close and stays there past the 5-minute
    # threshold by the last one.
    for minute in range(7):
        engine.on_tick(_tick(95, minute=minute, volume=1000 * (minute + 1)))
    engine.on_tick(_tick(95, minute=7, volume=1000))  # flush the last bar

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import EventLog, Position

        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
        events = session.exec(select(EventLog).where(EventLog.event_type == "STALE_LOSS_EXIT")).all()

    assert open_positions == []
    assert len(events) == 1
