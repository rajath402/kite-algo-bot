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


def _make_engine(strategies=None, lot_size=1):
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


def test_circuit_breaker_trips_and_squares_off_on_daily_loss_breach():
    from app.persistence import db as db_module
    from app.persistence.models import EventLog, Position, RuntimeConfig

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


def test_engine_alerts_once_on_circuit_breaker_trigger():
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.daily_loss_limit = 1.0
        session.add(config)
        session.commit()

    engine = _make_engine()
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 100, 90, 80, 70, 60, 50]

    with patch("app.engine.alert_circuit_breaker_triggered") as mock_alert:
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
        engine.on_tick(_tick(50, minute=len(closes), volume=1000))  # flush

    mock_alert.assert_called_once()


def test_engine_rounds_entry_quantity_to_lot_size():
    from app.persistence import db as db_module
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from sqlmodel import select
    from app.persistence.models import Position

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.max_capital_per_trade = 100_000  # plenty of headroom for several lots
        session.add(config)
        session.commit()

    # default_quantity=130 is not a multiple of lot_size=75 -> engine must round down to 75
    strategy = EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=130)
    engine = _make_engine(strategies={"ema_crossover": strategy}, lot_size=75)

    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i, volume=1000 * (i + 1)))
    engine.on_tick(_tick(115, minute=len(closes), volume=1000))  # flush

    with db_module.get_session() as session:
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()

    assert len(open_positions) == 1
    assert open_positions[0].quantity == 75
