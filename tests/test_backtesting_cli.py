import pytest
from unittest.mock import MagicMock, patch

FIXTURE = "backtesting/fixtures/sample_candles.csv"
BASE_ARGS = [
    "--symbol", "RELIANCE",
    "--exchange", "NSE",
    "--from", "2025-01-01",
    "--to", "2025-01-03",
    "--timeframe", "5",
    "--source", f"csv:{FIXTURE}",
]  # fmt: skip


def test_strategy_choices_include_all_registry_names_plus_all():
    from app.strategy.registry import AVAILABLE_FUTURES_STRATEGIES, AVAILABLE_STRATEGIES
    from backtesting.cli import _build_parser

    parser = _build_parser()
    strategy_action = next(a for a in parser._actions if a.dest == "strategy")

    assert set(strategy_action.choices) == (
        set(AVAILABLE_STRATEGIES.keys()) | set(AVAILABLE_FUTURES_STRATEGIES.keys()) | {"all"}
    )


def test_timeframe_rejects_unsupported_value():
    from backtesting.cli import _build_parser

    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([*BASE_ARGS[:-4], "--timeframe", "7", "--source", f"csv:{FIXTURE}"])


def test_build_data_source_dispatches_csv():
    from backtesting.cli import _build_data_source, _build_parser
    from backtesting.data_sources import CSVDataSource

    parser = _build_parser()
    args = parser.parse_args([*BASE_ARGS, "--strategy", "ema_crossover"])

    source, token = _build_data_source(args)

    assert isinstance(source, CSVDataSource)


def test_build_data_source_dispatches_kite_with_injected_factory():
    from backtesting.cli import _build_data_source, _build_parser
    from backtesting.data_sources import KiteHistoricalDataSource

    parser = _build_parser()
    args = parser.parse_args(
        ["--symbol", "RELIANCE", "--exchange", "NSE", "--from", "2025-01-01", "--to", "2025-01-03",
         "--timeframe", "5", "--source", "kite", "--instrument-token", "738561"]
    )  # fmt: skip

    fake_kite = MagicMock()
    source, token = _build_data_source(args, kite_factory=lambda: fake_kite)

    assert isinstance(source, KiteHistoricalDataSource)
    assert token == 738561


def test_build_data_source_rejects_unrecognized_source():
    from backtesting.cli import _build_data_source, _build_parser

    parser = _build_parser()
    args = parser.parse_args([*BASE_ARGS[:-2], "--source", "ftp:something"])

    with pytest.raises(ValueError, match="Unrecognized"):
        _build_data_source(args)


def test_main_smoke_run_against_fixture_prints_summary(capsys):
    from backtesting.cli import main

    exit_code = main([*BASE_ARGS, "--strategy", "ema_crossover"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "ema_crossover" in captured.out
    assert "Backtest: RELIANCE (NSE)" in captured.out


def test_main_help_exits_zero():
    from backtesting.cli import main

    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0


def test_dunder_main_help_exits_zero():
    import runpy
    import sys

    with patch.object(sys, "argv", ["backtesting", "--help"]):
        with pytest.raises(SystemExit) as exc_info:
            runpy.run_module("backtesting.__main__", run_name="__main__")
    assert exc_info.value.code == 0
