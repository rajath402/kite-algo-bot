"""Trade Recorder hooks: entry/exit reason threading, entry_context capture,
MAE/MFE running min/max, and risk-gate rejections landing in EventLog --
all wired through app/engine.py's real bar-close path (app/learning/ itself
is exercised in tests/test_learning_pipeline.py etc.), reusing test_engine.py's
existing TradingEngine-driving conventions.
"""

from datetime import datetime, timedelta

TOKEN = 222
SYMBOL = "RECORDERTEST"
ONE_MIN = timedelta(minutes=1)


def _tick(price, minute, volume=1000):
    from app.ingestion.candles import Tick

    return Tick(instrument_token=TOKEN, last_price=price, timestamp=datetime(2026, 7, 31, 9, 15) + timedelta(minutes=minute), volume_traded=volume)


def _make_engine(strategies=None, lot_size=1):
    from app.engine import TradingEngine
    from app.strategy.ema_crossover import EMACrossoverStrategy

    if strategies is None:
        strategies = {"ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)}
    return TradingEngine(
        instrument_token=TOKEN, tradingsymbol=SYMBOL, exchange="NSE", timeframe=ONE_MIN, strategies=strategies, lot_size=lot_size
    )


def test_entry_and_exit_reason_and_context_are_recorded():
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from sqlmodel import select

    db_module.init_db()
    engine = _make_engine()
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i))
    engine.on_tick(_tick(90, minute=len(closes)))

    with db_module.get_session() as session:
        positions = session.exec(select(Position).where(Position.status == "CLOSED")).all()

    assert len(positions) >= 1
    closed = positions[0]
    assert closed.entry_reason == "EMA9 crossed above EMA21"
    assert closed.exit_reason is not None and "crossed" in closed.exit_reason
    assert closed.entry_context is not None
    import json

    ctx = json.loads(closed.entry_context)
    assert isinstance(ctx, dict) and len(ctx) > 0


def test_mae_and_mfe_track_the_worst_and_best_unrealized_excursion():
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from sqlmodel import select

    db_module.init_db()
    engine = _make_engine()
    # Uptrend into an entry, then a dip below entry (MAE) followed by a rally
    # well above entry (MFE) before the crossover finally exits.
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 95, 130, 90]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i))
    engine.on_tick(_tick(90, minute=len(closes)))

    with db_module.get_session() as session:
        positions = session.exec(select(Position).where(Position.status == "CLOSED")).all()

    assert len(positions) >= 1
    closed = positions[0]
    assert closed.mae is not None and closed.mae < 0  # the dip below entry produced a negative excursion
    assert closed.mfe is not None and closed.mfe > 0  # the rally produced a positive excursion


def test_risk_gate_rejection_is_logged_to_event_log():
    from app.persistence import db as db_module
    from app.persistence.db import get_runtime_config
    from app.persistence.models import EventLog
    from sqlmodel import select

    db_module.init_db()
    with db_module.get_session() as session:
        config = get_runtime_config(session)
        config.max_capital_per_trade = 1  # tiny enough that any real price rounds the quantity to zero
        session.add(config)
        session.commit()

    engine = _make_engine()
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, minute=i))
    engine.on_tick(_tick(115, minute=len(closes)))

    with db_module.get_session() as session:
        rejections = session.exec(select(EventLog).where(EventLog.event_type == "SIGNAL_REJECTED")).all()

    assert len(rejections) >= 1
