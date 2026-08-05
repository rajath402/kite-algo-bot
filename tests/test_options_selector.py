from datetime import date, datetime, timedelta
from unittest.mock import MagicMock

NIFTY_AUG = {
    "instrument_token": 1001,
    "tradingsymbol": "NIFTY24AUGFUT",
    "name": "NIFTY",
    "expiry": date(2024, 8, 29),
    "lot_size": 50,
    "instrument_type": "FUT",
    "exchange": "NFO",
}
NIFTY_SEP = {
    "instrument_token": 1002,
    "tradingsymbol": "NIFTY24SEPFUT",
    "name": "NIFTY",
    "expiry": date(2024, 9, 26),
    "lot_size": 50,
    "instrument_type": "FUT",
    "exchange": "NFO",
}


def _kite(instruments=None, intraday_rows=None):
    kite = MagicMock()
    kite.instruments.return_value = instruments if instruments is not None else [NIFTY_AUG, NIFTY_SEP]
    kite.historical_data.return_value = intraday_rows or []
    return kite


def _permissive_config(session):
    from app.persistence import db as db_module

    config = db_module.get_runtime_config(session)
    config.options_enabled = True
    config.options_rollover_days_before_expiry = 2
    session.add(config)
    session.commit()
    session.refresh(config)
    return config


class _frozen_today:
    def __init__(self, as_of):
        self._as_of = as_of
        self._patcher = None

    def __enter__(self):
        from unittest.mock import patch

        self._patcher = patch("app.selection.options_selector.datetime")
        mock_datetime = self._patcher.start()
        mock_datetime.utcnow.return_value = datetime(self._as_of.year, self._as_of.month, self._as_of.day)
        return self

    def __exit__(self, *exc_info):
        self._patcher.stop()


def test_options_disabled_is_a_hard_noop():
    from app.persistence import db as db_module
    from app.selection.options_selector import evaluate_options_watchlist

    db_module.init_db()  # options_enabled defaults to False
    kite = _kite()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_options_watchlist(session, kite, config, active_tokens=set())

    assert decision.promote == []
    assert decision.demote == []
    kite.instruments.assert_not_called()


def test_promotes_an_enabled_index_to_its_signal_contract():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, OptionsIndexWatchlist
    from app.selection.options_selector import evaluate_options_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(OptionsIndexWatchlist(index_name="NIFTY", enabled=True))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 1)):
            decision = evaluate_options_watchlist(session, _kite(), config, active_tokens=set())

    assert len(decision.promote) == 1
    assert decision.promote[0].tradingsymbol == "NIFTY24AUGFUT"
    assert decision.promote[0].index_name == "NIFTY"
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 1001) is not None
        row = session.get(OptionsIndexWatchlist, "NIFTY")
        assert row.signal_tradingsymbol == "NIFTY24AUGFUT"
        assert row.signal_instrument_token == 1001


def test_does_nothing_once_already_on_the_correct_signal_contract():
    from app.persistence import db as db_module
    from app.persistence.models import OptionsIndexWatchlist
    from app.selection.options_selector import evaluate_options_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            OptionsIndexWatchlist(index_name="NIFTY", enabled=True, signal_instrument_token=1001, signal_tradingsymbol="NIFTY24AUGFUT")
        )
        session.commit()

    kite = _kite()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 1)):
            decision = evaluate_options_watchlist(session, kite, config, active_tokens={1001})

    assert decision.promote == []
    assert decision.demote == []
    kite.historical_data.assert_not_called()


def test_rolls_signal_contract_and_demotes_the_old_one():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, OptionsIndexWatchlist
    from app.selection.options_selector import evaluate_options_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            OptionsIndexWatchlist(index_name="NIFTY", enabled=True, signal_instrument_token=1001, signal_tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="options_index_signal"))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 28)):  # inside the 2-day rollover window
            decision = evaluate_options_watchlist(session, _kite(), config, active_tokens={1001})

    assert decision.demote == [1001]
    assert len(decision.promote) == 1
    assert decision.promote[0].tradingsymbol == "NIFTY24SEPFUT"
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 1001) is None
        assert session.get(ActiveInstrument, 1002) is not None


def test_rolling_the_signal_contract_increments_the_rollover_counter():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, OptionsIndexWatchlist
    from app.selection.options_selector import evaluate_options_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            OptionsIndexWatchlist(index_name="NIFTY", enabled=True, signal_instrument_token=1001, signal_tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="options_index_signal"))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 28)):
            evaluate_options_watchlist(session, _kite(), config, active_tokens={1001})

    with db_module.get_session() as session:
        row = session.get(OptionsIndexWatchlist, "NIFTY")
        assert row.rollover_count == 1
        assert row.last_rollover_at is not None


def test_demotes_when_index_gets_disabled():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, OptionsIndexWatchlist
    from app.selection.options_selector import evaluate_options_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            OptionsIndexWatchlist(index_name="NIFTY", enabled=False, signal_instrument_token=1001, signal_tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="options_index_signal"))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_options_watchlist(session, _kite(), config, active_tokens={1001})

    assert decision.demote == [1001]
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 1001) is None


def test_closes_an_open_option_position_when_its_signal_source_is_demoted():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, EventLog, OptionsIndexWatchlist, OrderIntent, Position
    from app.selection.options_selector import evaluate_options_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            OptionsIndexWatchlist(index_name="NIFTY", enabled=False, signal_instrument_token=1001, signal_tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="options_index_signal"))
        session.commit()

        intent = OrderIntent(
            id="intent-opt-1", strategy_name="options_orb", instrument_mode="index_options", tradingsymbol="NIFTY24AUG24800CE",
            exchange="NFO", transaction_type="BUY", quantity=50, order_type="MARKET", product="MIS", mode="paper", status="CONFIRMED",
        )
        session.add(intent)
        session.commit()
        session.add(
            Position(
                opening_intent_id=intent.id, strategy_name="options_orb", instrument_mode="index_options",
                tradingsymbol="NIFTY24AUG24800CE", exchange="NFO", direction="LONG", quantity=50, mode="paper",
                entry_price=150.0, last_price=160.0, underlying_tradingsymbol="NIFTY24AUGFUT", status="OPEN",
            )
        )
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_options_watchlist(session, _kite(), config, active_tokens={1001})

    assert decision.demote == [1001]
    with db_module.get_session() as session:
        from sqlmodel import select

        position = session.exec(select(Position).where(Position.tradingsymbol == "NIFTY24AUG24800CE")).first()
        events = session.exec(select(EventLog).where(EventLog.event_type == "OPTIONS_POSITION_CLOSED_FOR_DEMOTION")).all()
    assert position.status == "CLOSED"
    assert position.exit_price == 160.0
    assert len(events) == 1


def test_vetoes_demotion_when_a_held_option_cannot_be_closed():
    from unittest.mock import patch

    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, OptionsIndexWatchlist, OrderIntent, Position
    from app.selection.options_selector import evaluate_options_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            OptionsIndexWatchlist(index_name="NIFTY", enabled=False, signal_instrument_token=1001, signal_tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="options_index_signal"))
        session.commit()

        intent = OrderIntent(
            id="intent-opt-2", strategy_name="options_orb", instrument_mode="index_options", tradingsymbol="NIFTY24AUG24800CE",
            exchange="NFO", transaction_type="BUY", quantity=50, order_type="MARKET", product="MIS", mode="paper", status="CONFIRMED",
        )
        session.add(intent)
        session.commit()
        session.add(
            Position(
                opening_intent_id=intent.id, strategy_name="options_orb", instrument_mode="index_options",
                tradingsymbol="NIFTY24AUG24800CE", exchange="NFO", direction="LONG", quantity=50, mode="paper",
                entry_price=150.0, underlying_tradingsymbol="NIFTY24AUGFUT", status="OPEN",
            )
        )
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with patch("app.selection.options_selector.close_open_position", return_value=("failed", None)):
            decision = evaluate_options_watchlist(session, _kite(), config, active_tokens={1001})

    assert decision.demote == []
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 1001) is not None


def test_records_unresolved_decision_when_contract_resolution_fails():
    from app.persistence import db as db_module
    from app.persistence.models import OptionsIndexWatchlist
    from app.selection.options_selector import DECISION_UNRESOLVED, evaluate_options_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(OptionsIndexWatchlist(index_name="MIDCPNIFTY", enabled=True))
        session.commit()

    kite = _kite(instruments=[NIFTY_AUG])  # no MIDCPNIFTY contract in the master

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_options_watchlist(session, kite, config, active_tokens=set())

    assert decision.promote == []
    with db_module.get_session() as session:
        row = session.get(OptionsIndexWatchlist, "MIDCPNIFTY")
    assert row.last_decision == DECISION_UNRESOLVED
