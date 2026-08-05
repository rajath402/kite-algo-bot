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


def test_demotes_and_closes_an_open_position_when_the_instrument_fails_the_filter():
    """Reselection can now close a real open position, not just an idle
    slot — holding a position carries no protection of its own anymore.
    An instrument that fails the fundamental liquidity/volatility filter is
    demoted (and its position closed) unconditionally."""
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, EventLog, Position
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        # threshold that would fail everything if actually screened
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

    kite = _kite(daily_rows=_daily_rows())

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})

    assert decision.demote == [RELIANCE_TOKEN]
    with db_module.get_session() as session:
        from sqlmodel import select

        assert session.get(ActiveInstrument, RELIANCE_TOKEN) is None
        position = session.exec(select(Position).where(Position.tradingsymbol == "RELIANCE")).first()
        assert position.status == "CLOSED"
        events = session.exec(select(EventLog).where(EventLog.event_type == "POSITION_CLOSED_FOR_RESELECTION")).all()
        assert len(events) == 1


def test_an_open_position_can_be_closed_for_being_outranked_not_just_a_filter_failure():
    """The core reselection ask: an active instrument that still passes the
    filter but is outranked by a better-fired candidate loses its slot —
    and if it's holding a real position, that position gets closed too."""
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.max_concurrent_instruments = 1  # only one slot -- forces a head-to-head comparison
        session.add(config)
        session.commit()
        session.add(
            ActiveInstrument(
                instrument_token=RELIANCE_TOKEN, tradingsymbol="RELIANCE", exchange="NSE", promoted_by_strategy="ema_crossover"
            )
        )
        session.add(WatchlistInstrument(tradingsymbol="BBB", exchange="NSE", instrument_token=202))
        session.commit()
        _open_position(session, "RELIANCE")

    kite = _kite(daily_rows=_daily_rows(), intraday_rows=_intraday_rows())

    original = selector_module._all_firing_strategies
    # RELIANCE (active) fires nothing this cycle; BBB (fresh candidate) fires two -- BBB should win the only slot.
    selector_module._all_firing_strategies = (
        lambda strategies, engine, token, tradingsymbol, timeframe, candles: (
            [] if tradingsymbol == "RELIANCE" else ["ema_crossover", "orb"]
        )
    )
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})
    finally:
        selector_module._all_firing_strategies = original

    assert decision.demote == [RELIANCE_TOKEN]
    assert len(decision.promote) == 1
    assert decision.promote[0].tradingsymbol == "BBB"
    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position).where(Position.tradingsymbol == "RELIANCE")).first()
    assert position.status == "CLOSED"


def test_a_position_that_cannot_be_closed_vetoes_the_demotion():
    """If close_open_position() can't actually close the position (e.g. a
    live order that didn't go through), the instrument must stay active —
    removing its ActiveInstrument row/engine while a real position remains
    open and unwatched would orphan it."""
    from unittest.mock import patch

    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        config = db_module.get_runtime_config(session)
        config.watchlist_min_avg_volume = 999_999_999  # fails the filter -- would normally be demoted
        session.add(config)
        session.commit()
        session.add(
            ActiveInstrument(
                instrument_token=RELIANCE_TOKEN, tradingsymbol="RELIANCE", exchange="NSE", promoted_by_strategy="ema_crossover"
            )
        )
        session.commit()
        _open_position(session, "RELIANCE")

    kite = _kite(daily_rows=_daily_rows())

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with patch("app.selection.selector.close_open_position", return_value=("failed", None)):
            decision = evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})

    assert decision.demote == []
    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        assert session.get(ActiveInstrument, RELIANCE_TOKEN) is not None
        position = session.exec(select(Position).where(Position.tradingsymbol == "RELIANCE")).first()
        assert position.status == "OPEN"


def test_an_active_instrument_with_no_signal_loses_its_slot_to_a_firing_candidate():
    """Compares existing holdings against the watchlist directly: an active
    instrument with zero strategies firing this cycle is weaker than any
    fresh candidate with at least one -- it should lose the only slot."""
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.max_concurrent_instruments = 1
        session.add(config)
        session.commit()
        session.add(
            ActiveInstrument(
                instrument_token=RELIANCE_TOKEN, tradingsymbol="RELIANCE", exchange="NSE", promoted_by_strategy="ema_crossover"
            )
        )
        session.add(WatchlistInstrument(tradingsymbol="BBB", exchange="NSE", instrument_token=202))
        session.commit()
        # No open position this time -- an idle slot-holder, simplest case.

    kite = _kite(daily_rows=_daily_rows(), intraday_rows=_intraday_rows())

    original = selector_module._all_firing_strategies
    selector_module._all_firing_strategies = (
        lambda strategies, engine, token, tradingsymbol, timeframe, candles: (
            [] if tradingsymbol == "RELIANCE" else ["ema_crossover"]
        )
    )
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})
    finally:
        selector_module._all_firing_strategies = original

    assert decision.demote == [RELIANCE_TOKEN]
    assert [c.tradingsymbol for c in decision.promote] == ["BBB"]


def test_active_instruments_with_no_market_data_reserve_their_slot():
    """An active instrument that can't be screened this cycle (no data) is
    left untouched, but it must still count against max_concurrent_instruments
    -- otherwise a fresh promotion could push the real total over the cap."""
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.max_concurrent_instruments = 1  # exactly enough for the untouched active instrument, no room for a new one
        session.add(config)
        session.commit()
        session.add(
            ActiveInstrument(
                instrument_token=RELIANCE_TOKEN, tradingsymbol="RELIANCE", exchange="NSE", promoted_by_strategy="ema_crossover"
            )
        )
        session.add(WatchlistInstrument(tradingsymbol="BBB", exchange="NSE", instrument_token=202))
        session.commit()

    # RELIANCE's own historical_data call raises -> _screened_metrics returns (None, 0.0) -- "no data" branch.
    kite = _kite(daily_rows=_daily_rows(), intraday_rows=_intraday_rows())
    real_historical_data = kite.historical_data.side_effect

    def historical_data(instrument_token, from_dt, to_dt, interval):
        if instrument_token == RELIANCE_TOKEN and interval == "day":
            raise RuntimeError("simulated Kite outage for this symbol")
        return real_historical_data(instrument_token, from_dt, to_dt, interval)

    kite.historical_data.side_effect = historical_data

    original = selector_module._all_firing_strategies
    selector_module._all_firing_strategies = lambda *a, **k: ["ema_crossover"]
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})
    finally:
        selector_module._all_firing_strategies = original

    assert decision.demote == []  # RELIANCE left alone -- couldn't be judged, not outranked
    assert decision.promote == []  # but BBB does NOT get promoted either -- no free slot to give it
    with db_module.get_session() as session:
        from app.persistence.models import ActiveInstrument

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

    # Isolate this test to the slot-capping logic: both candidates "fire"
    # identically, so the only thing under test is that only
    # `available_slots` get promoted (the tie is broken by insertion order
    # since sort() is stable and both candidates are otherwise equal).
    original = selector_module._all_firing_strategies
    selector_module._all_firing_strategies = lambda *a, **k: ["ema_crossover"]
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens=set())
    finally:
        selector_module._all_firing_strategies = original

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


def test_daily_screening_is_reused_for_the_rest_of_the_day_no_repeat_kite_call():
    """The durable, restart-proof cache: a row already screened today must
    never trigger a second kite.historical_data() call that same day."""
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.watchlist_min_avg_volume = 999_999_999  # fails filter — stays on the watchlist across cycles
        session.add(config)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        session.commit()

    kite = _kite(daily_rows=_daily_rows())

    for _ in range(3):
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            evaluate_watchlist(session, kite, config, active_tokens=set())

    assert kite.historical_data.call_count == 1


def test_screening_cache_survives_watchlist_row_removed_and_readded_same_day():
    """The fix: removing a WatchlistInstrument row and re-adding the same
    symbol later the same day must reuse the already-known-today numbers
    via SymbolScreeningCache, instead of forgetting them just because the
    row itself is brand new."""
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.watchlist_min_avg_volume = 999_999_999  # fails filter — stays on the watchlist
        session.add(config)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        session.commit()

    kite = _kite(daily_rows=_daily_rows())

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens=set())

    assert kite.historical_data.call_count == 1

    # Simulate "removed, then re-added the same day": delete the row and
    # insert a brand-new one for the same symbol.
    with db_module.get_session() as session:
        from sqlmodel import select

        old_row = session.exec(select(WatchlistInstrument)).first()
        session.delete(old_row)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens=set())

    # No new Kite call — the new row picked up today's cached numbers instead.
    assert kite.historical_data.call_count == 1

    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_screened_at is not None
    assert row.last_avg_volume is not None


def test_screening_cache_is_shared_between_active_and_watchlist_rows():
    """An ActiveInstrument's screening (demotion pass) populates the same
    symbol-keyed cache a WatchlistInstrument row for that symbol would
    then reuse."""
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.watchlist_min_avg_volume = 999_999_999  # impossible — always demoted, never promoted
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

    # Cycle 1: ActiveInstrument gets screened (and demoted) — populates the cache.
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})
    assert decision.demote == [RELIANCE_TOKEN]
    assert kite.historical_data.call_count == 1

    # Now a fresh WatchlistInstrument row for the same symbol appears later the same day.
    with db_module.get_session() as session:
        session.add(WatchlistInstrument(tradingsymbol="RELIANCE", exchange="NSE", instrument_token=RELIANCE_TOKEN))
        session.commit()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens=set())

    # Reused the ActiveInstrument screening's cached result — no second Kite call.
    assert kite.historical_data.call_count == 1


def test_records_failed_liquidity_decision_with_detail():
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection.selector import DECISION_FAILED_LIQUIDITY, evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.watchlist_min_avg_volume = 999_999_999
        session.add(config)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        session.commit()

    kite = _kite(daily_rows=_daily_rows(volume=1000))

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens=set())

    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == DECISION_FAILED_LIQUIDITY
    assert "999,999,999" in row.last_decision_detail
    assert row.last_screened_at is not None


def test_records_failed_volatility_decision_with_detail():
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection.selector import DECISION_FAILED_VOLATILITY, evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.watchlist_min_avg_volume = 0
        config.watchlist_min_atr_pct = 999  # impossible — flat candles have ~0 ATR anyway
        session.add(config)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        session.commit()

    kite = _kite(daily_rows=_daily_rows())

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens=set())

    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == DECISION_FAILED_VOLATILITY


def test_records_no_signal_decision_when_filter_passes_but_nothing_fires():
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection.selector import DECISION_NO_SIGNAL, evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)  # trivial thresholds — always passes
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        session.commit()

    # Flat intraday candle -> no strategy fires an entry signal
    kite = _kite(daily_rows=_daily_rows(), intraday_rows=_intraday_rows(n=1))

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens=set())

    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == DECISION_NO_SIGNAL


def test_records_promoted_decision_with_the_firing_strategy():
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        session.commit()

    kite = _kite(daily_rows=_daily_rows(), intraday_rows=_intraday_rows())

    original = selector_module._all_firing_strategies
    selector_module._all_firing_strategies = lambda *a, **k: ["ema_crossover"]
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens=set())
    finally:
        selector_module._all_firing_strategies = original

    assert len(decision.promote) == 1
    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == selector_module.DECISION_PROMOTED
    assert "ema_crossover" in row.last_decision_detail


def test_records_outranked_decision_for_rows_past_the_cap():
    """Under the full-scan design, every qualifying row is still screened
    and strategy-checked even when no slots are free — the cap is applied
    only after ranking, not before any Kite call."""
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.max_concurrent_instruments = 0  # no slots at all
        session.add(config)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE"))
        session.commit()

    kite = _kite(daily_rows=_daily_rows(), intraday_rows=_intraday_rows(), ltp_map={"NSE:AAA": 201})

    original = selector_module._all_firing_strategies
    selector_module._all_firing_strategies = lambda *a, **k: ["ema_crossover"]
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            selector_module.evaluate_watchlist(session, kite, config, active_tokens=set())
    finally:
        selector_module._all_firing_strategies = original

    kite.historical_data.assert_called()  # full scan still screens and checks strategies
    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == selector_module.DECISION_OUTRANKED
    assert "0 slot(s)" in row.last_decision_detail


def test_ranks_strategy_agreement_count_ahead_of_inr_volume():
    """Primary sort key is strategies-fired count, not turnover: a candidate
    with more strategies agreeing must win the only slot even if a rival has
    far higher INR volume."""
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.max_concurrent_instruments = 1  # only one slot — forces a ranking decision
        session.add(config)
        session.commit()
        # AAA: huge INR turnover (volume 100k @ close 1000) but only 1 strategy fires.
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        # BBB: tiny INR turnover (volume 1k @ close 100) but 2 strategies agree.
        session.add(WatchlistInstrument(tradingsymbol="BBB", exchange="NSE", instrument_token=202))
        session.commit()

    def historical_data(instrument_token, from_dt, to_dt, interval):
        volume, price = (100_000, 1000) if instrument_token == 201 else (1_000, 100)
        if interval == "day":
            return _daily_rows(volume=volume)
        return [
            {
                "date": datetime(2026, 7, 31, 9, 15),
                "open": price,
                "high": price + 1,
                "low": price - 1,
                "close": price,
                "volume": 500,
            }
        ]

    kite = MagicMock()
    kite.historical_data.side_effect = historical_data

    original = selector_module._all_firing_strategies
    selector_module._all_firing_strategies = (
        lambda strategies, engine, token, tradingsymbol, timeframe, candles: (
            ["ema_crossover"] if tradingsymbol == "AAA" else ["ema_crossover", "orb"]
        )
    )
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens=set())
    finally:
        selector_module._all_firing_strategies = original

    assert len(decision.promote) == 1
    assert decision.promote[0].tradingsymbol == "BBB"


def test_ranks_by_inr_volume_when_strategy_agreement_ties():
    """When agreement count ties, higher INR turnover (avg volume x latest
    close) wins the slot, not raw share volume."""
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.max_concurrent_instruments = 1
        session.add(config)
        session.commit()
        # AAA: fewer shares traded (10k) but a much higher price (2000) -> bigger INR turnover.
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        # BBB: more shares traded (50k) but a low price (10) -> smaller INR turnover.
        session.add(WatchlistInstrument(tradingsymbol="BBB", exchange="NSE", instrument_token=202))
        session.commit()

    def historical_data(instrument_token, from_dt, to_dt, interval):
        volume, price = (10_000, 2000) if instrument_token == 201 else (50_000, 10)
        if interval == "day":
            return _daily_rows(volume=volume)
        return [
            {
                "date": datetime(2026, 7, 31, 9, 15),
                "open": price,
                "high": price + 1,
                "low": price - 1,
                "close": price,
                "volume": 500,
            }
        ]

    kite = MagicMock()
    kite.historical_data.side_effect = historical_data

    original = selector_module._all_firing_strategies
    selector_module._all_firing_strategies = lambda *a, **k: ["ema_crossover"]  # same agreement count for both
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens=set())
    finally:
        selector_module._all_firing_strategies = original

    assert len(decision.promote) == 1
    assert decision.promote[0].tradingsymbol == "AAA"  # 10,000 x 2000 = 20,000,000 > 50,000 x 10 = 500,000


def test_ranks_by_atr_pct_when_agreement_and_inr_volume_both_tie():
    """Final tiebreak is ATR% when strategy agreement count and INR volume
    are identical between two candidates."""
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection import selector as selector_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.max_concurrent_instruments = 1
        config.watchlist_atr_period = 3  # short period so a handful of daily rows is enough for a real ATR
        session.add(config)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="AAA", exchange="NSE", instrument_token=201))
        session.add(WatchlistInstrument(tradingsymbol="BBB", exchange="NSE", instrument_token=202))
        session.commit()

    def _volatile_daily_rows(spread):
        # Same volume and closing price for both symbols (so avg_volume and
        # INR volume tie exactly) — only the high/low spread differs, which
        # is all compute_atr_pct's true-range calculation is sensitive to.
        return [
            {
                "date": datetime(2026, 1, 1) + timedelta(days=i),
                "open": 100,
                "high": 100 + spread,
                "low": 100 - spread,
                "close": 100,
                "volume": 1000,
            }
            for i in range(5)
        ]

    def historical_data(instrument_token, from_dt, to_dt, interval):
        spread = 20 if instrument_token == 201 else 1  # AAA has far wider daily swings -> higher ATR%
        if interval == "day":
            return _volatile_daily_rows(spread)
        return [
            {"date": datetime(2026, 7, 31, 9, 15), "open": 100, "high": 101, "low": 99, "close": 100, "volume": 500}
        ]

    kite = MagicMock()
    kite.historical_data.side_effect = historical_data

    original = selector_module._all_firing_strategies
    selector_module._all_firing_strategies = lambda *a, **k: ["ema_crossover"]  # same agreement count for both
    try:
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            decision = selector_module.evaluate_watchlist(session, kite, config, active_tokens=set())
    finally:
        selector_module._all_firing_strategies = original

    assert len(decision.promote) == 1
    assert decision.promote[0].tradingsymbol == "AAA"


def test_records_active_decision_for_a_currently_active_watchlist_row():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument
    from app.selection.selector import DECISION_ACTIVE, evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(WatchlistInstrument(tradingsymbol="RELIANCE", exchange="NSE", instrument_token=RELIANCE_TOKEN))
        session.add(
            ActiveInstrument(
                instrument_token=RELIANCE_TOKEN,
                tradingsymbol="RELIANCE",
                exchange="NSE",
                promoted_by_strategy="ema_crossover",
            )
        )
        session.commit()
        _open_position(session, "RELIANCE")  # keeps it active through the demotion pass too

    kite = _kite(daily_rows=_daily_rows())

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})

    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == DECISION_ACTIVE


def test_records_demoted_decision_on_the_matching_watchlist_row():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument
    from app.selection.selector import DECISION_DEMOTED, evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        config = _permissive_config(session)
        config.watchlist_min_avg_volume = 999_999_999  # impossible — will fail on demotion re-screen
        session.add(config)
        session.commit()
        session.add(WatchlistInstrument(tradingsymbol="RELIANCE", exchange="NSE", instrument_token=RELIANCE_TOKEN))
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
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == DECISION_DEMOTED


def test_records_token_unresolved_decision():
    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection.selector import DECISION_TOKEN_UNRESOLVED, evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(WatchlistInstrument(tradingsymbol="UNKNOWN", exchange="NSE"))  # no instrument_token yet
        session.commit()

    kite = _kite()
    kite.ltp.side_effect = Exception("symbol not found")

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens=set())

    with db_module.get_session() as session:
        from sqlmodel import select

        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == DECISION_TOKEN_UNRESOLVED


def test_disabling_an_active_instruments_watchlist_row_demotes_it_without_rescreening():
    """Disabling a watchlist row must actually stop an already-active
    instrument from trading (matching app/selection/futures_selector.py's
    existing behavior), not just exclude it from future promotion."""
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument
    from app.selection.selector import DECISION_DEMOTED, evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            WatchlistInstrument(tradingsymbol="RELIANCE", exchange="NSE", instrument_token=RELIANCE_TOKEN, enabled=False)
        )
        session.add(ActiveInstrument(instrument_token=RELIANCE_TOKEN, tradingsymbol="RELIANCE", exchange="NSE", promoted_by_strategy="ema_crossover"))
        session.commit()

    kite = _kite()  # no daily/intraday rows configured -- a call here would return [] and fail differently, proving no re-screen happened

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})

    assert decision.demote == [RELIANCE_TOKEN]
    assert decision.promote == []
    kite.historical_data.assert_not_called()  # disabled -- never screened, just demoted

    with db_module.get_session() as session:
        from sqlmodel import select

        assert session.get(ActiveInstrument, RELIANCE_TOKEN) is None
        row = session.exec(select(WatchlistInstrument)).first()
    assert row.last_decision == DECISION_DEMOTED


def test_disabling_an_active_instrument_closes_its_open_position():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, Position, WatchlistInstrument
    from app.selection.selector import evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            WatchlistInstrument(tradingsymbol="RELIANCE", exchange="NSE", instrument_token=RELIANCE_TOKEN, enabled=False)
        )
        session.add(ActiveInstrument(instrument_token=RELIANCE_TOKEN, tradingsymbol="RELIANCE", exchange="NSE", promoted_by_strategy="ema_crossover"))
        session.commit()
        _open_position(session, "RELIANCE")

    kite = _kite()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})

    with db_module.get_session() as session:
        from sqlmodel import select

        position = session.exec(select(Position).where(Position.tradingsymbol == "RELIANCE")).first()
    assert position.status == "CLOSED"


def test_an_enabled_active_instrument_is_unaffected_by_the_disabled_check():
    from app.persistence import db as db_module
    from app.selection.selector import evaluate_watchlist
    from app.persistence.models import ActiveInstrument, WatchlistInstrument

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(
            WatchlistInstrument(tradingsymbol="RELIANCE", exchange="NSE", instrument_token=RELIANCE_TOKEN, enabled=True)
        )
        session.add(ActiveInstrument(instrument_token=RELIANCE_TOKEN, tradingsymbol="RELIANCE", exchange="NSE", promoted_by_strategy="ema_crossover"))
        session.commit()

    kite = _kite(daily_rows=_daily_rows())

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        decision = evaluate_watchlist(session, kite, config, active_tokens={RELIANCE_TOKEN})

    assert RELIANCE_TOKEN not in decision.demote


class _BrokenStrategy:
    """A strategy whose on_bar() always raises -- simulates the exact
    unprotected-failure scenario that used to silently discard an entire
    equity selection cycle (see app/selection/selector.py::_all_firing_strategies)."""

    required_indicators = set()

    def on_bar(self, snapshot, position):
        raise RuntimeError("boom — simulated strategy bug")


def _uptrend_candles(n=20, start_price=100.0):
    from app.ingestion.candles import Candle

    tf = timedelta(minutes=5)
    start = datetime(2026, 7, 31, 9, 15)
    candles = []
    price = start_price
    for i in range(n):
        close = price + 2  # steady uptrend
        candles.append(
            Candle(instrument_token=RELIANCE_TOKEN, timeframe=tf, start_time=start + i * tf, end_time=start + (i + 1) * tf, open=price, high=close + 1, low=price - 1, close=close, volume=1000)
        )
        price = close
    return candles


def test_all_firing_strategies_isolates_a_strategy_that_raises():
    from app.selection.selector import _all_firing_strategies
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from app.strategy.indicators import IndicatorEngine

    strategies = {
        "broken": _BrokenStrategy(),
        "ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=1),
    }
    fired = _all_firing_strategies(strategies, IndicatorEngine(), RELIANCE_TOKEN, "RELIANCE", timedelta(minutes=5), _uptrend_candles())

    assert "broken" not in fired  # raised -- treated as "didn't fire", never propagated


def test_evaluate_watchlist_survives_every_strategy_raising_for_every_symbol():
    """The exact failure mode this whole isolation fix targets: previously,
    ANY strategy raising on ANY symbol discarded the whole cycle's decision
    (caught only by app.runner._run_selection_cycle's broad catch-all, which
    silently returns None -- zero promotions, zero demotions, forever, until
    fixed). Now it must not even raise, let alone wipe out other candidates."""
    from unittest.mock import patch

    from app.persistence import db as db_module
    from app.persistence.models import WatchlistInstrument
    from app.selection.selector import DECISION_NO_SIGNAL, evaluate_watchlist

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)
        session.add(WatchlistInstrument(tradingsymbol="RELIANCE", exchange="NSE"))
        session.add(WatchlistInstrument(tradingsymbol="TCS", exchange="NSE"))
        session.commit()

    kite = _kite(daily_rows=_daily_rows(), intraday_rows=_intraday_rows(n=5))
    kite.ltp.side_effect = lambda key: {key: {"instrument_token": 222}}

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        with patch("app.selection.selector.build_default_strategies", return_value={"broken": _BrokenStrategy()}):
            decision = evaluate_watchlist(session, kite, config, active_tokens=set())  # must not raise

    assert decision.promote == []  # the only available strategy always "fails to fire" -- correctly no promotion
    with db_module.get_session() as session:
        from sqlmodel import select

        rows = session.exec(select(WatchlistInstrument)).all()
    # both symbols were actually screened (not abandoned) -- each got a real decision, not silence
    assert {row.last_decision for row in rows} == {DECISION_NO_SIGNAL}


def test_selection_cycle_failure_is_logged_to_event_log_not_just_the_python_logger():
    from unittest.mock import patch

    from app.persistence import db as db_module
    from app.persistence.db import get_runtime_config
    from app.persistence.models import EventLog
    from app.runner import _run_selection_cycle
    from sqlmodel import select

    db_module.init_db()
    with db_module.get_session() as session:
        _permissive_config(session)

    with patch("app.broker.kite_client.get_kite", return_value=MagicMock()), patch(
        "app.selection.selector.evaluate_watchlist", side_effect=RuntimeError("simulated total failure")
    ):
        result = _run_selection_cycle(active_tokens=set())

    assert result is None
    with db_module.get_session() as session:
        events = session.exec(select(EventLog).where(EventLog.event_type == "SELECTION_CYCLE_FAILED")).all()
    assert len(events) == 1
    assert "simulated total failure" in events[0].message
