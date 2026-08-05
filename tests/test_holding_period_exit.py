from datetime import datetime

from app.config import InstrumentMode, TradingMode


def _open_position(session, tradingsymbol, instrument_mode, entry_time, exchange="NSE", quantity=10, entry_price=100, mode=TradingMode.PAPER):
    from app.persistence.models import OrderIntent, Position

    intent = OrderIntent(
        id=f"intent-{tradingsymbol}-{entry_time.isoformat()}",
        strategy_name="ema_crossover",
        instrument_mode=instrument_mode,
        tradingsymbol=tradingsymbol,
        exchange=exchange,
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
        instrument_mode=instrument_mode,
        tradingsymbol=tradingsymbol,
        exchange=exchange,
        direction="LONG",
        quantity=quantity,
        mode=mode,
        entry_price=entry_price,
        entry_time=entry_time,
        last_price=entry_price,
        status="OPEN",
    )
    session.add(position)
    session.commit()
    return position


def test_equity_and_futures_positions_have_no_cap_by_default():
    from app.execution import holding_period_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, "RELIANCE", InstrumentMode.EQUITY_INTRADAY, entry_time=datetime(2026, 1, 1, 9, 15))
        _open_position(session, "NIFTYFUT", InstrumentMode.FUTURES, entry_time=datetime(2026, 1, 1, 9, 15), exchange="NFO")

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        # Ten days later -- still no cap for either mode by default.
        holding_period_exit.check_and_enforce(session, config, datetime(2026, 1, 10, 9, 15))

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        assert all(p.status == "OPEN" for p in session.exec(select(Position)).all())


def test_options_position_closes_past_the_default_180_minute_cap():
    from app.execution import holding_period_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(
            session, "NIFTY26AUG24800CE", InstrumentMode.INDEX_OPTIONS, entry_time=datetime(2026, 1, 1, 9, 15), exchange="NFO"
        )

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        holding_period_exit.check_and_enforce(session, config, datetime(2026, 1, 1, 12, 16))  # 181 minutes later

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "CLOSED"


def test_options_position_stays_open_before_the_default_cap():
    from app.execution import holding_period_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(
            session, "NIFTY26AUG24800CE", InstrumentMode.INDEX_OPTIONS, entry_time=datetime(2026, 1, 1, 9, 15), exchange="NFO"
        )

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        holding_period_exit.check_and_enforce(session, config, datetime(2026, 1, 1, 12, 14))  # 179 minutes later

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "OPEN"


def test_futures_override_caps_holding_even_though_the_default_is_unlimited():
    from app.execution import holding_period_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, "NIFTYFUT", InstrumentMode.FUTURES, entry_time=datetime(2026, 1, 1, 9, 15), exchange="NFO")

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.futures_max_holding_minutes = 60
        session.add(config)
        session.commit()
        holding_period_exit.check_and_enforce(session, config, datetime(2026, 1, 1, 10, 16))  # 61 minutes later

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "CLOSED"


def test_options_override_can_raise_the_cap_above_the_180_minute_default():
    from app.execution import holding_period_exit
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(
            session, "NIFTY26AUG24800CE", InstrumentMode.INDEX_OPTIONS, entry_time=datetime(2026, 1, 1, 9, 15), exchange="NFO"
        )

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.options_max_holding_minutes = 240
        session.add(config)
        session.commit()
        holding_period_exit.check_and_enforce(session, config, datetime(2026, 1, 1, 12, 16))  # 181 minutes later -- past the default, not the override

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()

    assert position.status == "OPEN"
