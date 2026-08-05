def test_every_instrument_mode_has_a_profile():
    from app.config import InstrumentMode
    from app.instruments.profile import INSTRUMENT_PROFILES

    assert set(INSTRUMENT_PROFILES.keys()) == set(InstrumentMode)


def test_equity_profile_matches_pre_existing_dashboard_exchange_set():
    from app.config import InstrumentMode
    from app.instruments.profile import INSTRUMENT_PROFILES

    profile = INSTRUMENT_PROFILES[InstrumentMode.EQUITY_INTRADAY]
    assert profile.exchanges == frozenset({"NSE", "BSE"})
    assert profile.has_expiry is False
    assert profile.has_greeks is False
    assert profile.backtesting_supported is True


def test_futures_and_options_profiles_share_the_fo_exchange_set():
    from app.config import InstrumentMode
    from app.instruments.profile import INSTRUMENT_PROFILES

    futures = INSTRUMENT_PROFILES[InstrumentMode.FUTURES]
    options = INSTRUMENT_PROFILES[InstrumentMode.INDEX_OPTIONS]
    assert futures.exchanges == frozenset({"NFO", "BFO"})
    assert options.exchanges == frozenset({"NFO", "BFO"})
    assert futures.has_expiry is True
    assert options.has_expiry is True


def test_only_options_profile_declares_greeks_and_backtesting_unsupported():
    from app.config import InstrumentMode
    from app.instruments.profile import INSTRUMENT_PROFILES

    options = INSTRUMENT_PROFILES[InstrumentMode.INDEX_OPTIONS]
    assert options.has_greeks is True
    assert options.backtesting_supported is False
    assert "index_options" in options.backtesting_unsupported_reason
    assert "futures_orb" in options.backtesting_unsupported_reason

    futures = INSTRUMENT_PROFILES[InstrumentMode.FUTURES]
    assert futures.has_greeks is False
    assert futures.backtesting_supported is True
    assert futures.backtesting_unsupported_reason is None


def test_cost_model_factories_match_the_paper_trading_charge_rate_presets():
    from app.config import InstrumentMode
    from app.instruments.profile import INSTRUMENT_PROFILES
    from paper_trading.cost_model import ChargeRates

    assert INSTRUMENT_PROFILES[InstrumentMode.EQUITY_INTRADAY].cost_model_factory() == ChargeRates.for_equity_intraday()
    assert INSTRUMENT_PROFILES[InstrumentMode.FUTURES].cost_model_factory() == ChargeRates.for_futures()
    assert INSTRUMENT_PROFILES[InstrumentMode.INDEX_OPTIONS].cost_model_factory() == ChargeRates.for_options()
