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
BANKNIFTY_AUG = {
    "instrument_token": 2001,
    "tradingsymbol": "BANKNIFTY24AUGFUT",
    "name": "BANKNIFTY",
    "expiry": date(2024, 8, 29),
    "lot_size": 15,
    "instrument_type": "FUT",
    "exchange": "NFO",
}


def _kite(instruments=None, intraday_rows=None):
    kite = MagicMock()
    kite.instruments.return_value = instruments if instruments is not None else [NIFTY_AUG, NIFTY_SEP, BANKNIFTY_AUG]
    kite.historical_data.return_value = intraday_rows or []
    return kite


def _permissive_config(session):
    from app.persistence import db as db_module

    config = db_module.get_runtime_config(session)
    config.futures_enabled = True
    config.futures_rollover_days_before_expiry = 2
    session.add(config)
    session.commit()
    session.refresh(config)
    return config


def test_futures_disabled_is_a_hard_noop():
    from app.persistence import db as db_module
    from app.selection.futures_selector import evaluate_futures_watchlist

    db_module.init_db()  # futures_enabled defaults to False
    kite = _kite()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_futures_watchlist(session, kite, config, active_tokens=set())

    assert decision.promote == []
    assert decision.demote == []
    kite.instruments.assert_not_called()


def test_promotes_an_enabled_index_to_its_current_contract():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, FuturesIndexWatchlist
    from app.selection.futures_selector import evaluate_futures_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(FuturesIndexWatchlist(index_name="NIFTY", enabled=True))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 1)):
            decision = evaluate_futures_watchlist(session, _kite(), config, active_tokens=set())

    assert len(decision.promote) == 1
    assert decision.promote[0].tradingsymbol == "NIFTY24AUGFUT"
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 1001) is not None
        row = session.get(FuturesIndexWatchlist, "NIFTY")
        assert row.tradingsymbol == "NIFTY24AUGFUT"
        assert row.instrument_token == 1001


def test_does_nothing_once_already_on_the_correct_contract():
    from app.persistence import db as db_module
    from app.persistence.models import FuturesIndexWatchlist
    from app.selection.futures_selector import evaluate_futures_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            FuturesIndexWatchlist(index_name="NIFTY", enabled=True, instrument_token=1001, tradingsymbol="NIFTY24AUGFUT")
        )
        session.commit()

    kite = _kite()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 1)):
            decision = evaluate_futures_watchlist(session, kite, config, active_tokens={1001})

    assert decision.promote == []
    assert decision.demote == []
    kite.historical_data.assert_not_called()  # already correct -- no redundant intraday fetch


def test_rolls_to_new_contract_and_demotes_the_old_one():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, FuturesIndexWatchlist
    from app.selection.futures_selector import evaluate_futures_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            FuturesIndexWatchlist(index_name="NIFTY", enabled=True, instrument_token=1001, tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="futures_index_enabled"))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        # 1 day before August expiry -- inside the 2-day rollover window -> should roll to September.
        with _frozen_today(date(2024, 8, 28)):
            decision = evaluate_futures_watchlist(session, _kite(), config, active_tokens={1001})

    assert decision.demote == [1001]
    assert len(decision.promote) == 1
    assert decision.promote[0].tradingsymbol == "NIFTY24SEPFUT"
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 1001) is None
        assert session.get(ActiveInstrument, 1002) is not None


def test_rolling_to_a_new_contract_increments_the_rollover_counter():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, FuturesIndexWatchlist
    from app.selection.futures_selector import evaluate_futures_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            FuturesIndexWatchlist(index_name="NIFTY", enabled=True, instrument_token=1001, tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="futures_index_enabled"))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 28)):
            evaluate_futures_watchlist(session, _kite(), config, active_tokens={1001})

    with db_module.get_session() as session:
        row = session.get(FuturesIndexWatchlist, "NIFTY")
        assert row.rollover_count == 1
        assert row.last_rollover_at is not None
        assert row.tradingsymbol == "NIFTY24SEPFUT"


def test_first_ever_activation_does_not_count_as_a_rollover():
    from app.persistence import db as db_module
    from app.persistence.models import FuturesIndexWatchlist
    from app.selection.futures_selector import evaluate_futures_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(FuturesIndexWatchlist(index_name="NIFTY", enabled=True))  # never activated before
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 1)):
            evaluate_futures_watchlist(session, _kite(), config, active_tokens=set())

    with db_module.get_session() as session:
        row = session.get(FuturesIndexWatchlist, "NIFTY")
        assert row.rollover_count == 0
        assert row.last_rollover_at is None


def test_demotes_when_index_gets_disabled():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, FuturesIndexWatchlist
    from app.selection.futures_selector import evaluate_futures_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            FuturesIndexWatchlist(index_name="NIFTY", enabled=False, instrument_token=1001, tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="futures_index_enabled"))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_futures_watchlist(session, _kite(), config, active_tokens={1001})

    assert decision.demote == [1001]
    assert decision.promote == []
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 1001) is None


def test_closes_an_open_position_when_rolling_to_a_new_contract():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, EventLog, FuturesIndexWatchlist, Position
    from app.selection.futures_selector import evaluate_futures_watchlist
    from tests.test_circuit_breaker import _open_position

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            FuturesIndexWatchlist(index_name="NIFTY", enabled=True, instrument_token=1001, tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="futures_index_enabled"))
        session.commit()
        _open_position(session, "NIFTY24AUGFUT", entry_price=24000, quantity=50, last_price=24100)

    with db_module.get_session() as session:
        from sqlmodel import select

        # _open_position defaults exchange="NSE" -- align it to NFO so it matches the ActiveInstrument row.
        position = session.exec(select(Position).where(Position.tradingsymbol == "NIFTY24AUGFUT")).first()
        position.exchange = "NFO"
        session.add(position)
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with _frozen_today(date(2024, 8, 28)):
            decision = evaluate_futures_watchlist(session, _kite(), config, active_tokens={1001})

    assert decision.demote == [1001]
    with db_module.get_session() as session:
        from sqlmodel import select

        position = session.exec(select(Position).where(Position.tradingsymbol == "NIFTY24AUGFUT")).first()
        events = session.exec(select(EventLog).where(EventLog.event_type == "FUTURES_CONTRACT_DEMOTED")).all()
    assert position.status == "CLOSED"
    assert len(events) == 1


def test_vetoes_demotion_when_the_position_cannot_be_closed():
    from unittest.mock import patch

    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, FuturesIndexWatchlist, Position
    from app.selection.futures_selector import evaluate_futures_watchlist
    from tests.test_circuit_breaker import _open_position

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            FuturesIndexWatchlist(index_name="NIFTY", enabled=False, instrument_token=1001, tradingsymbol="NIFTY24AUGFUT")
        )
        session.add(ActiveInstrument(instrument_token=1001, tradingsymbol="NIFTY24AUGFUT", exchange="NFO", promoted_by_strategy="futures_index_enabled"))
        session.commit()
        _open_position(session, "NIFTY24AUGFUT", entry_price=24000, quantity=50, last_price=24100)

    with db_module.get_session() as session:
        from sqlmodel import select

        position = session.exec(select(Position).where(Position.tradingsymbol == "NIFTY24AUGFUT")).first()
        position.exchange = "NFO"
        session.add(position)
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with patch("app.selection.futures_selector.close_open_position", return_value=("failed", None)):
            decision = evaluate_futures_watchlist(session, _kite(), config, active_tokens={1001})

    assert decision.demote == []
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 1001) is not None


def test_records_unresolved_decision_when_contract_resolution_fails():
    from app.persistence import db as db_module
    from app.persistence.models import FuturesIndexWatchlist
    from app.selection.futures_selector import DECISION_UNRESOLVED, evaluate_futures_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(FuturesIndexWatchlist(index_name="MIDCPNIFTY", enabled=True))
        session.commit()

    kite = _kite(instruments=[NIFTY_AUG])  # no MIDCPNIFTY contract in the master

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_futures_watchlist(session, kite, config, active_tokens=set())

    assert decision.promote == []
    with db_module.get_session() as session:
        row = session.get(FuturesIndexWatchlist, "MIDCPNIFTY")
    assert row.last_decision == DECISION_UNRESOLVED


class _frozen_today:
    """Patches datetime.utcnow() inside futures_selector so "today" for
    rollover/contract-resolution purposes is deterministic, without
    touching contracts.py's own datetime.utcnow() call (its daily cache
    key) -- that one just needs to be some consistent date across a test,
    which the real clock already provides within a single test run."""

    def __init__(self, as_of: date):
        self._as_of = as_of
        self._patcher = None

    def __enter__(self):
        from unittest.mock import patch

        self._patcher = patch("app.selection.futures_selector.datetime")
        mock_datetime = self._patcher.start()
        mock_datetime.utcnow.return_value = datetime(self._as_of.year, self._as_of.month, self._as_of.day)
        return self

    def __exit__(self, *exc_info):
        self._patcher.stop()
