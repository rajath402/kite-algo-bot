from datetime import datetime


def _closed_position(exit_time, net_pnl):
    from app.config import InstrumentMode
    from paper_trading.simulator import PaperPosition

    return PaperPosition(
        strategy_name="ema_crossover",
        tradingsymbol="RELIANCE",
        direction="LONG",
        quantity=1,
        entry_price=100.0,
        entry_time=exit_time,
        status="CLOSED",
        exit_price=110.0,
        exit_time=exit_time,
        gross_pnl=net_pnl,
        costs=0.0,
        net_pnl=net_pnl,
    )


def test_score_backtest_result_matches_score_card_from_trades_directly():
    from app.adaptive.scoring import score_card_from_trades
    from backtesting.results import BacktestResult
    from backtesting.scoring import score_backtest_result

    trades = [
        _closed_position(datetime(2025, 1, 1, 10, 0), 50.0),
        _closed_position(datetime(2025, 1, 2, 10, 0), -20.0),
    ]
    result = BacktestResult(strategy_name="ema_crossover", trades=trades, equity_curve=[])

    via_adapter = score_backtest_result(result, max_capital_per_trade=10_000)
    via_direct = score_card_from_trades("ema_crossover", result.date_pnl_pairs, 10_000)

    assert via_adapter == via_direct
