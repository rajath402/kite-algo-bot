from datetime import timedelta


def _fixture_source():
    from backtesting.data_sources import CSVDataSource

    return CSVDataSource("backtesting/fixtures/sample_candles.csv")


def _run(strategy="all", instrument_mode=None):
    from datetime import datetime

    from app.config import InstrumentMode
    from backtesting.runner import run_backtest

    kwargs = {}
    if instrument_mode is not None:
        kwargs["instrument_mode"] = InstrumentMode(instrument_mode)

    return run_backtest(
        strategy,
        _fixture_source(),
        instrument_token=1,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        timeframe=timedelta(minutes=5),
        from_date=datetime(2025, 1, 1),
        to_date=datetime(2025, 1, 3),
        **kwargs,
    )


def test_run_backtest_all_returns_one_summary_per_registry_strategy():
    from app.strategy.registry import AVAILABLE_STRATEGIES, build_default_strategies

    summaries = _run("all")

    assert set(summaries.keys()) == set(build_default_strategies().keys())
    assert set(summaries.keys()) == set(AVAILABLE_STRATEGIES.keys())
    for summary in summaries.values():
        assert summary.score_card is not None


def test_run_backtest_single_strategy_returns_exactly_one_key():
    summaries = _run("ema_crossover")

    assert list(summaries.keys()) == ["ema_crossover"]


def test_run_backtest_unknown_strategy_raises_with_valid_names_listed():
    try:
        _run("not_a_real_strategy")
        assert False, "expected ValueError"
    except ValueError as exc:
        message = str(exc)
        assert "ema_crossover" in message
        assert "not_a_real_strategy" in message


def test_run_backtest_score_card_is_ineligible_for_a_short_fixture():
    summaries = _run("ema_crossover")

    # the sample fixture spans one session — nowhere near 20 trading days
    assert summaries["ema_crossover"].score_card.eligible is False


def test_run_backtest_futures_instrument_mode_resolves_the_futures_registry():
    from app.strategy.registry import AVAILABLE_FUTURES_STRATEGIES

    summaries = _run("all", instrument_mode="futures")

    assert set(summaries.keys()) == set(AVAILABLE_FUTURES_STRATEGIES.keys())
    assert "futures_orb" in summaries
    assert "ema_crossover" not in summaries  # the equity registry must not leak in


def test_run_backtest_equity_strategy_name_is_unknown_under_futures_instrument_mode():
    try:
        _run("ema_crossover", instrument_mode="futures")
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "futures_orb" in str(exc)  # lists futures-registry names, not equity ones


def test_run_backtest_index_options_raises_a_clear_unsupported_error():
    """Deliberate limitation, not an oversight: Options strategies fire off
    the underlying's candles but trade a resolved option contract, and this
    backtester has no historical option-premium data source — silently
    replaying against the underlying's own price would produce a wrong,
    misleading P&L number rather than a merely-approximate one."""
    try:
        _run("all", instrument_mode="index_options")
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "index_options" in str(exc)
        assert "futures_orb" in str(exc)  # points at the supported alternative


def test_run_backtest_futures_defaults_to_the_instrument_profiles_tick_size():
    # Wiring check only -- the actual rounding math is covered in
    # tests/test_backtesting_replay.py. This just confirms run_backtest
    # resolves and threads a tick_size through without crashing, for both
    # the auto-resolved (futures -> 0.05) and explicitly-overridden cases.
    summaries = _run("all", instrument_mode="futures")
    assert all(s.score_card is not None for s in summaries.values())


def test_run_backtest_accepts_an_explicit_tick_size_override():
    from datetime import datetime, timedelta

    from app.config import InstrumentMode
    from backtesting.runner import run_backtest

    summaries = run_backtest(
        "futures_orb",
        _fixture_source(),
        instrument_token=1,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        timeframe=timedelta(minutes=5),
        from_date=datetime(2025, 1, 1),
        to_date=datetime(2025, 1, 3),
        instrument_mode=InstrumentMode.FUTURES,
        tick_size=1.0,
    )
    assert summaries["futures_orb"].score_card is not None
