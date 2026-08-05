import json
from datetime import datetime, timedelta


def _make_intent(session, intent_id="intent-1"):
    from app.config import InstrumentMode, TradingMode
    from app.persistence.models import OrderIntent

    session.add(
        OrderIntent(
            id=intent_id,
            strategy_name="ema_crossover",
            instrument_mode=InstrumentMode.EQUITY_INTRADAY,
            tradingsymbol="RELIANCE",
            exchange="NSE",
            transaction_type="BUY",
            quantity=2,
            order_type="MARKET",
            product="MIS",
            mode=TradingMode.PAPER,
            status="CONFIRMED",
        )
    )
    session.commit()


def _closed_position(**overrides):
    from app.config import InstrumentMode, TradingMode
    from app.persistence.models import Position

    defaults = dict(
        opening_intent_id="intent-1",
        strategy_name="ema_crossover",
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        direction="LONG",
        quantity=2,
        mode=TradingMode.PAPER,
        entry_price=100.0,
        entry_time=datetime(2026, 7, 31, 9, 15),
        exit_price=105.0,
        exit_time=datetime(2026, 7, 31, 9, 20),
        status="CLOSED",
        gross_pnl=10.0,
        costs=1.0,
        net_pnl=9.0,
        entry_reason="EMA9 crossed above EMA21",
        exit_reason="EMA9 crossed below EMA21",
        mae=-3.0,
        mfe=12.0,
    )
    defaults.update(overrides)
    return Position(**defaults)


def test_build_trade_csv_shape_and_filename():
    from app.learning.trade_export import build_trade_csv
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _make_intent(session)
        session.add(_closed_position(entry_context=json.dumps({"ema9": 101.5, "rsi": 55.0})))
        session.commit()

        csv_text, filename = build_trade_csv(session)

    lines = csv_text.strip().splitlines()
    header = lines[0].split(",")
    assert "entry_reason" in header
    assert "exit_reason" in header
    assert "mae" in header
    assert "mfe" in header
    assert "ctx_ema9" in header
    assert "ctx_rsi" in header
    assert len(lines) == 2  # header + one trade row
    assert filename.startswith("trade_export_") and filename.endswith(".csv")


def test_build_trade_csv_handles_missing_entry_context_gracefully():
    from app.learning.trade_export import build_trade_csv
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _make_intent(session, "intent-2")
        session.add(_closed_position(opening_intent_id="intent-2", entry_context=None))
        session.commit()
        csv_text, _ = build_trade_csv(session)

    lines = csv_text.strip().splitlines()
    assert len(lines) == 2  # no crash, no ctx_* columns since no trade had any context


def test_build_trade_csv_only_includes_closed_positions():
    from app.config import InstrumentMode, TradingMode
    from app.learning.trade_export import build_trade_csv
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    with db_module.get_session() as session:
        _make_intent(session, "intent-3")
        session.add(
            Position(
                opening_intent_id="intent-3",
                strategy_name="ema_crossover",
                instrument_mode=InstrumentMode.EQUITY_INTRADAY,
                tradingsymbol="RELIANCE",
                exchange="NSE",
                direction="LONG",
                quantity=1,
                mode=TradingMode.PAPER,
                entry_price=100.0,
                status="OPEN",
            )
        )
        session.commit()
        csv_text, _ = build_trade_csv(session)

    lines = csv_text.strip().splitlines()
    assert len(lines) == 1  # header only — the OPEN position must not appear


def test_build_trade_csv_since_filter():
    from app.learning.trade_export import build_trade_csv
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _make_intent(session, "intent-old")
        _make_intent(session, "intent-new")
        session.add(_closed_position(opening_intent_id="intent-old", exit_time=datetime(2026, 7, 1, 9, 20)))
        session.add(_closed_position(opening_intent_id="intent-new", exit_time=datetime(2026, 7, 31, 9, 20)))
        session.commit()
        csv_text, _ = build_trade_csv(session, since=datetime(2026, 7, 20))

    lines = csv_text.strip().splitlines()
    assert len(lines) == 2  # header + only the recent trade
