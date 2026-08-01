from datetime import timedelta


def _fixture_source():
    from backtesting.data_sources import CSVDataSource

    return CSVDataSource("backtesting/fixtures/sample_candles.csv")


def _run(strategy="all"):
    from datetime import datetime

    from backtesting.runner import run_backtest

    return run_backtest(
        strategy,
        _fixture_source(),
        instrument_token=1,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        timeframe=timedelta(minutes=5),
        from_date=datetime(2025, 1, 1),
        to_date=datetime(2025, 1, 3),
    )


def test_run_backtest_all_returns_one_summary_per_registry_strategy():
    from app.strategy.registry import AVAILABLE_STRATEGIES, build_default_strategies

    summaries = _run("all")

    assert set(summaries.keys()) == set(build_default_strategies().keys())
    assert set(summaries.keys()) == set(AVAILABLE_STRATEGIES.keys())
    assert "rsi_vwap" in summaries  # exercises IndicatorEngine's VWAP path, not just EMA-based ones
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
