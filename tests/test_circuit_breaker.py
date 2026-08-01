from datetime import datetime, timedelta
from unittest.mock import patch

from app.config import InstrumentMode, TradingMode


def _open_position(session, tradingsymbol, entry_price, quantity, last_price, strategy_name="ema_crossover"):
    from app.persistence.models import OrderIntent, Position

    intent = OrderIntent(
        id=f"intent-{tradingsymbol}-{quantity}-{entry_price}",
        strategy_name=strategy_name,
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol=tradingsymbol,
        exchange="NSE",
        transaction_type="BUY",
        quantity=quantity,
        order_type="MARKET",
        product="MIS",
        mode=TradingMode.PAPER,
        status="CONFIRMED",
    )
    session.add(intent)
    session.commit()
    session.refresh(intent)

    position = Position(
        opening_intent_id=intent.id,
        strategy_name=strategy_name,
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol=tradingsymbol,
        exchange="NSE",
        direction="LONG",
        quantity=quantity,
        mode=TradingMode.PAPER,
        entry_price=entry_price,
        entry_time=datetime(2026, 7, 31, 9, 15),
        last_price=last_price,
        status="OPEN",
    )
    session.add(position)
    session.commit()
    return position


def test_portfolio_loss_trips_even_though_no_single_instrument_breaches_alone():
    """The direct regression test for the bug found in research: the old
    per-engine circuit breaker only ever looked at ONE instrument's
    unrealized P&L, so two positions each losing less than daily_loss_limit
    individually — but more than it combined — would never trip. The
    portfolio-wide check must catch this."""
    from app.execution import circuit_breaker
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.daily_loss_limit = 700  # neither position alone breaches; combined they do
        session.add(config)
        session.commit()

    with db_module.get_session() as session:
        _open_position(session, "RELIANCE", entry_price=100, quantity=10, last_price=60)  # -400 unrealized
        _open_position(session, "TCS", entry_price=200, quantity=10, last_price=165)  # -350 unrealized

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with patch("app.execution.circuit_breaker.alert_circuit_breaker_triggered"):
            circuit_breaker.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 20))

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        config = db_module.get_runtime_config(session)
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()

    assert config.circuit_breaker_tripped is True
    assert open_positions == []  # both instruments squared off, not just the "worst" one


def test_trip_closes_every_open_position_across_every_instrument():
    from app.execution import circuit_breaker
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.daily_loss_limit = 1.0
        session.add(config)
        session.commit()

    with db_module.get_session() as session:
        _open_position(session, "RELIANCE", entry_price=100, quantity=5, last_price=90)
        _open_position(session, "TCS", entry_price=200, quantity=5, last_price=190)
        _open_position(session, "INFY", entry_price=50, quantity=5, last_price=45)

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with patch("app.execution.circuit_breaker.alert_circuit_breaker_triggered"):
            circuit_breaker.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 20))

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        closed = session.exec(select(Position).where(Position.status == "CLOSED")).all()

    assert {p.tradingsymbol for p in closed} == {"RELIANCE", "TCS", "INFY"}


def test_stale_position_excluded_from_unrealized_sum_without_crashing():
    from app.execution import circuit_breaker
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.daily_loss_limit = 100_000  # nothing should trip here
        session.add(config)
        session.commit()

    with db_module.get_session() as session:
        _open_position(session, "RELIANCE", entry_price=100, quantity=5, last_price=None)  # just promoted, no tick yet

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        circuit_breaker.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 20))  # must not raise

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)

    assert config.circuit_breaker_tripped is False


def test_circuit_breaker_trips_and_squares_off_on_daily_loss_breach():
    """Relocated from tests/test_engine.py: the trip logic now lives in
    app.execution.circuit_breaker, called by TradingEngine.on_bar_close()
    rather than implemented on the engine itself."""
    from app.persistence import db as db_module
    from app.persistence.models import EventLog, Position
    from tests.test_engine import _make_engine, _tick

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.daily_loss_limit = 1.0  # trivially small — any losing trade trips it
        session.add(config)
        session.commit()

    engine = _make_engine()
    # up then sharply down: BUY on the up-cross, then a hard reversal that's a losing exit
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 100, 90, 80, 70, 60, 50]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
    engine.on_tick(_tick(50, minute=len(closes), volume=1000))  # flush

    with db_module.get_session() as session:
        from sqlmodel import select

        config = db_module.get_runtime_config(session)
        events = session.exec(select(EventLog).where(EventLog.event_type == "CIRCUIT_BREAKER_TRIGGERED")).all()
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()

    assert config.circuit_breaker_tripped is True
    assert len(events) >= 1
    assert open_positions == []  # squared off, not just frozen


def test_engine_alerts_once_on_circuit_breaker_trigger():
    """Relocated from tests/test_engine.py — patch target moved to the new module."""
    from app.persistence import db as db_module
    from tests.test_engine import _make_engine, _tick

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.daily_loss_limit = 1.0
        session.add(config)
        session.commit()

    engine = _make_engine()
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 100, 90, 80, 70, 60, 50]

    with patch("app.execution.circuit_breaker.alert_circuit_breaker_triggered") as mock_alert:
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
        engine.on_tick(_tick(50, minute=len(closes), volume=1000))  # flush

    mock_alert.assert_called_once()


def test_new_trading_day_resets_a_previously_tripped_breaker():
    from app.execution import circuit_breaker
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.daily_loss_limit = 100_000  # won't re-trip today
        config.circuit_breaker_tripped = True
        config.circuit_breaker_tripped_on = "2026-07-30"  # yesterday
        session.add(config)
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        circuit_breaker.check_and_enforce(session, config, datetime(2026, 7, 31, 9, 20))

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)

    assert config.circuit_breaker_tripped is False
    assert config.circuit_breaker_tripped_on is None
