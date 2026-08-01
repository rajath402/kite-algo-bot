from datetime import datetime, timedelta
from unittest.mock import MagicMock

from app.config import InstrumentMode, TradingMode

RELIANCE_TOKEN = 111


def _kite(daily_rows=None, intraday_rows=None, ltp_map=None):
    kite = MagicMock()

    def historical_data(instrument_token, from_dt, to_dt, interval):
        if interval == "day":
            return daily_rows or []
        return intraday_rows or []

    kite.historical_data.side_effect = historical_data
    if ltp_map:
        kite.ltp.side_effect = lambda key: {key: {"instrument_token": ltp_map[key]}}
    return kite


def _daily_rows(n=5, volume=1000):
    return [
        {"date": datetime(2026, 1, 1) + timedelta(days=i), "open": 100, "high": 102, "low": 98, "close": 100, "volume": volume}
        for i in range(n)
    ]


def _intraday_rows(n=1):
    return [
        {"date": datetime(2026, 7, 31, 9, 15) + timedelta(minutes=5 * i), "open": 100, "high": 101, "low": 99, "close": 100, "volume": 500}
        for i in range(n)
    ]


def _permissive_config(session):
    from app.persistence import db as db_module

    config = db_module.get_runtime_config(session)
    config.auto_select_enabled = True
    config.watchlist_min_avg_volume = 0
    config.watchlist_min_atr_pct = 0
    config.max_concurrent_instruments = 4
    session.add(config)
    session.commit()
    session.refresh(config)
    return config


def _open_position(session, tradingsymbol, exchange="NSE"):
    from app.persistence.models import OrderIntent, Position

    intent = OrderIntent(
        id=f"intent-{tradingsymbol}",
        strategy_name="ema_crossover",
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol=tradingsymbol,
        exchange=exchange,
        transaction_type="BUY",
        quantity=1,
        order_type="MARKET",
        product="MIS",
        mode=TradingMode.PAPER,
        status="CONFIRMED",
    )
    session.add(intent)
    session.commit()

    from app.persistence.models import Position

    position = Position(
        opening_intent_id=intent.id,
        strategy_name="ema_crossover",
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol=tradingsymbol,
        exchange=exchange,
        direction="LONG",
        quantity=1,
        mode=TradingMode.PAPER,
        entry_price=100,
        entry_time=datetime(2026, 7, 31, 9, 15),
        status="OPEN",
    )
    session.add(position)
    session.commit()


def test_auto_select_disabled_is_a_hard_noop():
    from app.persistence import db as db_module
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()  # auto_select_enabled defaults to False
    kite = _kite()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_watchlist(session, kite, config, active_tokens=set())

    assert decision.promote == []
    assert decision.demote == []
    kite.historical_data.assert_not_called()
    kite.ltp.assert_not_called()


def test_never_demotes_a_token_with_an_open_position():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        # thresholds that would fail everything if actually screened
        config = db_module.get_runtime_config(session)
        config.watchlist_min_avg_volume = 999_999_999
        session.add(config)
        session.commit()

        session.add(
            ActiveInstrument(
                instrument_token=RELIANCE_TOKEN,
                tradingsymbol="RELIANCE",
                exchange="NSE",
                promoted_by_strategy="ema_crossover",
            )
        )
        session.commit()
        _open_position(session, "RELIANCE")

    kite = _kite()  # never even consulted for this token — open position skips screening entirely

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})

    assert decision.demote == []
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, RELIANCE_TOKEN) is not None


def test_demotes_a_flat_instrument_that_fails_the_filter():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        config = db_module.get_runtime_config(session)
        config.watchlist_min_avg_volume = 999_999_999  # impossible to pass
        session.add(config)
        session.commit()

        session.add(
            ActiveInstrument(
                instrument_token=RELIANCE_TOKEN,
                tradingsymbol="RELIANCE",
                exchange="NSE",
                promoted_by_strategy="ema_crossover",
            )
        )
        session.commit()

    kite = _kite(daily_rows=_daily_rows())

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})

    assert decision.demote == [RELIANCE_TOKEN]
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, RELIANCE_TOKEN) is None


def test_promotes_only_up_to_available_slots():
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.max_concurrent_instruments = 1
        session.add(config)
        session.commit()

        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE"))
        session.add(WatchlistInstrument(tradingsymbol="BBB", exchange="NSE"))
        session.commit()

    kite = _kite(
        daily_rows=_daily_rows(),
        intraday_rows=_intraday_rows(),
        ltp_map={"NSE:AAA": 201, "NSE:BBB": 202},
    )

    # Isolate this test to the slot-capping logic: both candidates "fire",
    # so the only thing under test is that only `available_slots` get promoted.
    original = selector_module._first_firing_strategy
    selector_module._first_firing_strategy = lambda *a, **k: "ema_crossover"
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens=set())
    finally:
        selector_module._first_firing_strategy = original

    assert len(decision.promote) == 1


def test_instrument_token_resolution_is_cached_across_cycles():
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.watchlist_min_avg_volume = 999_999_999  # fails after resolving — irrelevant to caching
        session.add(config)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE"))
        session.commit()

    kite = _kite(daily_rows=_daily_rows(), ltp_map={"NSE:AAA": 201})

    for _ in range(2):
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            evaluate_watchlist(session, kite, config, active_tokens=set())

    kite.ltp.assert_called_once()

    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.instrument_token == 201
